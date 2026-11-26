"""TaroKit Disk Inspector desktop UI for Windows 10 and 11."""

import csv
import json
import math
import os
import queue
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import aipage
import comfy
import devpages
import engine
import memory
import verdict
import windows


BG, PANEL, LINE = '#f7f5f9', '#ffffff', '#ded8e5'
NAV, NAV_HOVER, ACCENT = '#302639', '#493955', '#694b88'
INK, MUTED, PALE = '#30263b', '#685e72', '#efe8f6'
FONT = 'Microsoft JhengHei UI'
BODY, TITLE = 9, 14  # points: 9 pt is 12 px at 100% scaling
APP_TITLE = 'TaroKit AI開發人員磁碟巡覽'
TAGLINE = '記憶體、硬碟好貴啊！'
VERSION = '0.2.1'
DATA_DIR = devpages.DATA
TAROKIT_URL = 'https://tarokit.com/'
KOFI_URL = 'https://ko-fi.com/M4H82A8SOS'
BRAND_ASSETS = Path(__file__).resolve().parent / 'assets'
PAGE = 250
MODES = {
    'overview': ('空間總覽', '查看容量和佔用最多的資料夾。'),
    'growth': ('空間變化', '用同一範圍的基準，找出這次新出現、變大或變小的檔案。'),
    'plan': ('清理計畫', '依目標容量，先列可刪除的檔案，再列已比對的重複副本。'),
    'large': ('大檔案', '每個檔案標出「這是什麼」：綠色可以刪，橘色看你需不需要，紅色不要直接刪。'),
    'models': ('ComfyUI 模型', '以你提供的工作流和模型資料夾核對檔名引用。'),
    'dupes': ('重複檔案', '對達到門檻的檔案進行完整 SHA-256 內容比對。'),
    'types': ('檔案類型', '按副檔名推定種類，查看每一類的總量。'),
    'age': ('檔案年代', '按最後修改日期分組，雙擊查看明細。'),
    'old': ('久未修改', '顯示超過指定天數未修改的檔案。'),
    'downloads': ('下載資料夾', '檢視下載項目、舊安裝程式和壓縮檔。'),
    'all': ('全部檔案', '搜尋檔名、路徑或副檔名。'),
    'issues': ('略過的項目', '沒有計入的項目和原因：多半是連結（實際檔案在別處，已計入）、沒有權限或雲端預留檔。最多顯示 200 筆。'),
}
PAGES = {'quick': '一鍵清理', 'projects': '開發專案產物', 'ai': 'AI 模型', 'about': '關於'}
NAVIGATION = (('清理', ('quick', 'projects', 'ai', 'models')),
              ('磁碟分析（需掃描）', ('overview', 'large', 'dupes', 'downloads', 'old', 'types', 'age', 'growth', 'plan', 'all', 'issues')))
VERDICT_COLORS = {verdict.GREEN: ('#14532d', '#e8f7ee'), verdict.AMBER: ('#7c4a03', '#fff5e3'),
                  verdict.RED: ('#8b1d1d', '#fdeceb')}
VERDICT_FILTERS = ('全部', '只看可刪除', '只看看情況', '只看不能刪')
# ComfyUI reference status → verdict colour: unused models are the deletion candidates.
MODEL_COLORS = {'未找到直接引用': verdict.GREEN, '同名待核對': verdict.AMBER, '缺工作流證據': verdict.AMBER,
                '有直接引用': verdict.RED, '引用檔未找到': verdict.AMBER}
FILE_COLUMNS = [('name', '檔名', 240), ('size', '大小', 88), ('what', '這是什麼', 250),
                ('advice', '可以刪嗎', 92), ('mtime', '最後修改', 96), ('folder', '位置', 330)]
AGE_LABELS = ('30 天內', '30–89 天', '90–364 天', '365 天以上')


def pretty(size):
    amount = float(size)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if amount < 1024 or unit == 'TB':
            return f'{amount:,.0f} {unit}' if unit == 'B' else f'{amount:,.2f} {unit}'
        amount /= 1024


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
    splash = tk.Toplevel(root)
    splash.withdraw()
    splash.title(APP_TITLE)
    splash.overrideredirect(True)
    paper, purple = '#faf6f2', '#654a91'
    surface = tk.Frame(splash, bg=paper, highlightbackground='#cfc0dd', highlightthickness=1)
    surface.pack(fill='both', expand=True)
    tk.Frame(surface, bg=purple, height=px(root, 4)).pack(fill='x')
    splash.artwork = logo(splash, 'disk-inspector.png', 120)
    tk.Label(surface, image=splash.artwork, bg=paper, bd=0).pack(pady=(px(root, 30), px(root, 10)))
    tk.Label(surface, text='TaroKit', bg=paper, fg=purple, font=('Segoe UI', 13, 'bold')).pack()
    tk.Label(surface, text='AI開發人員磁碟巡覽', bg=paper, fg='#30223f', font=(FONT, 22, 'bold')).pack(padx=px(root, 24))
    tk.Label(surface, text=TAGLINE, bg=paper, fg=purple, font=(FONT, 11, 'bold')).pack(pady=(px(root, 6), 0))
    tk.Label(surface, text='正在啟動…', bg=paper, fg='#665874', font=(FONT, 10)).pack(pady=(px(root, 12), px(root, 24)))
    splash.update_idletasks()
    width = max(px(root, 420), splash.winfo_reqwidth())
    height = splash.winfo_reqheight()
    left, top, right, bottom = windows.work_area() or (0, 0, splash.winfo_screenwidth(), splash.winfo_screenheight())
    x = left + max(0, (right - left - width) // 2)
    y = top + max(0, (bottom - top - height) // 2)
    splash.geometry(f'{width}x{height}+{x}+{y}')
    splash.deiconify()
    return splash


def launch_with_splash(root, index_directory):
    root.withdraw()
    splash = show_splash(root)
    started = time.monotonic()

    def reveal():
        splash.destroy()
        root.deiconify()

    def initialize():
        try:
            App(root, index_directory)
        except Exception as error:
            splash.destroy()
            messagebox.showerror('啟動失敗', str(error), parent=root)
            root.destroy()
            return
        remaining = max(0, round((0.8 - (time.monotonic() - started)) * 1000))
        root.after(remaining, reveal)

    root.after(40, initialize)
    return splash


class AboutPage:
    """Shown in the content area instead of a separate window."""

    def __init__(self, parent, app):
        self.frame = tk.Frame(parent, bg=BG)
        unit = lambda size: px(app.root, size)
        tk.Label(self.frame, text='關於', bg=BG, fg=INK, font=(FONT, TITLE, 'bold'), anchor='w').pack(fill='x')
        card = tk.Frame(self.frame, bg=PANEL, highlightbackground=LINE, highlightthickness=1, padx=unit(24), pady=unit(20))
        card.pack(fill='x', pady=(unit(10), 0))
        head = tk.Frame(card, bg=PANEL)
        head.pack(fill='x')
        self.artwork = logo(app.root, 'disk-inspector.png', 72)
        tk.Label(head, image=self.artwork, bg=PANEL, bd=0).pack(side='left', padx=(0, unit(16)))
        text = tk.Frame(head, bg=PANEL)
        text.pack(side='left', fill='x', expand=True)
        tk.Label(text, text=APP_TITLE, bg=PANEL, fg=INK, font=(FONT, 13, 'bold'), anchor='w').pack(fill='x')
        tk.Label(text, text=TAGLINE, bg=PANEL, fg='#654a91', font=(FONT, BODY, 'bold'), anchor='w').pack(fill='x', pady=(unit(2), 0))
        tk.Label(text, text=f'版本 {VERSION}', bg=PANEL, fg=MUTED, font=(FONT, BODY), anchor='w').pack(fill='x', pady=(unit(2), 0))
        details = (
            '給 Windows 開發者和本機 AI 使用者的磁碟清理工具。綠色可以刪、橘色看情況、紅色不要直接刪。',
            '刪除前都會列出清單確認；大檔案和 AI 模型會移到資源回收筒，快取直接刪除。',
            f'掃描結果與設定位置：{DATA_DIR}',
        )
        for line in details:
            tk.Label(card, text=line, bg=PANEL, fg=INK, font=(FONT, BODY), anchor='w', justify='left',
                     wraplength=unit(820)).pack(fill='x', pady=(unit(10) if line is details[0] else unit(4), 0))
        links = tk.Frame(card, bg=PANEL)
        links.pack(fill='x', pady=(unit(16), 0))
        button(links, 'TaroKit 官網', lambda: app.shell(TAROKIT_URL), True).pack(side='left')
        self.kofi_badge = logo(app.root, 'kofi-button.png', 145)
        ttk.Button(links, image=self.kofi_badge, text='在 Ko-fi 支持 TaroKit', compound='image',
                   cursor='hand2', command=lambda: app.shell(KOFI_URL)).pack(side='left', padx=unit(8))
        button(links, '開啟資料資料夾', lambda: app.shell(str(DATA_DIR))).pack(side='left')


class App:
    def __init__(self, root, index_directory):
        self.root = root
        self.index_directory = Path(index_directory)
        self.database = None
        self.db = None
        self.live_db = None
        self.models_database = self.index_directory / 'model-audit.sqlite'
        self.models_db = engine.connect(self.models_database)
        self.models_db.execute(comfy.SCHEMA)
        self.models_db.execute('PRAGMA journal_mode=WAL')
        self.model_roots, self.workflow_roots = [], []
        self.model_filter = tk.StringVar(value='全部結果')
        self.model_summary = None
        self.verdict_filter = tk.StringVar(value='全部')
        self.large_threshold = tk.StringVar(value='0.5')
        self.pages = {}
        self.page_count = (None, None)
        self.view_token = 0
        self.view_connection = None
        self.loading_count = False
        self.download_cache = (None, [])
        self.drive_list = windows.drives()
        self.cancel = threading.Event()
        self.events = queue.Queue()
        self.job = None
        self.worker = None
        self.closing = False
        self.mode = 'overview'
        self.page = 0
        self.sort = ('size', True)
        self.folder = self.file_folder = self.type_filter = self.age_filter = None
        self.count = self.total = self.skipped = 0
        self.dupe_summary = None
        self.dupe_issues = []
        self.scan_date = None
        self.partial = False
        self.baseline_info = self.plan_info = None
        self.target = tk.StringVar(value='20')
        self.plan_volume = tk.StringVar(value=next((p for p, f in self.drive_list if f), ''))
        self.scope = tk.StringVar(value='所有本機固定磁碟')
        self.fast_scan = tk.BooleanVar(value=True)
        self.selected_folder = ''
        self.threshold = tk.StringVar(value='1')
        self.days = tk.StringVar(value='365')
        self.search = tk.StringVar()
        self.query_text = ''
        self.status = tk.StringVar(value='選取磁碟或資料夾，然後開始掃描。')
        self.detail = tk.StringVar(value='')
        self.empty_text = ''
        self.page_text = tk.StringVar()
        self.metrics = [tk.StringVar(value='—') for _ in range(4)]
        self.rows = {}
        self.nav = {}
        self.chart_data = []
        self.chart_paths = {}
        self.root.title(f'{APP_TITLE} {VERSION}')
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
        self.show('quick')
        self.root.after(80, self.poll)

    def style(self):
        style = ttk.Style()
        style.theme_use('clam')
        style.configure('.', font=(FONT, BODY), background=BG, foreground=INK)
        padding = (px(self.root, 10), px(self.root, 3 if self.short_window else 6))
        style.configure('TButton', background=PANEL, foreground=INK, padding=padding, bordercolor=LINE)
        style.map('TButton', background=[('active', PALE)], foreground=[('disabled', '#8190a6')])
        style.configure('Primary.TButton', background=ACCENT, foreground='white', bordercolor=ACCENT)
        style.map('Primary.TButton', background=[('disabled', '#d4ddec'), ('active', '#51366e')],
                  foreground=[('disabled', MUTED), ('!disabled', 'white')])
        style.configure('Treeview', background=PANEL, fieldbackground=PANEL, bordercolor=LINE,
                        rowheight=px(self.root, 26), font=(FONT, BODY), foreground=INK)
        style.configure('Treeview.Heading', background='#eee9f2', foreground=INK, font=(FONT, BODY, 'bold'), padding=5)
        style.map('Treeview', background=[('selected', ACCENT)], foreground=[('selected', 'white')])
        style.configure('Horizontal.TProgressbar', troughcolor='#e8e0ee', background=ACCENT, bordercolor=BG)

    def build(self):
        unit = lambda size: px(self.root, size)
        side = tk.Frame(self.root, bg=NAV, width=unit(206))
        side.pack(side='left', fill='y')
        side.pack_propagate(False)
        brand = tk.Frame(side, bg=NAV)
        brand.pack(fill='x', padx=unit(16), pady=(unit(20), unit(16)))
        tk.Label(brand, image=self.brand_mark, bg=NAV, bd=0).pack(side='left', padx=(0, unit(9)))
        brand_text = tk.Frame(brand, bg=NAV)
        brand_text.pack(side='left', fill='x', expand=True)
        tk.Label(brand_text, text='TaroKit', bg=NAV, fg='#c9b6e7', font=('Segoe UI', 9, 'bold'), anchor='w').pack(fill='x')
        tk.Label(brand_text, text='AI開發人員\n磁碟巡覽', bg=NAV, fg='white', font=(FONT, 13, 'bold'), anchor='w', justify='left').pack(fill='x')
        tk.Label(side, text=TAGLINE, bg=NAV, fg='#c9b6e7', font=(FONT, 9), anchor='w').pack(fill='x', padx=unit(18), pady=(0, unit(8)))
        button(side, 'Windows 儲存空間', lambda: self.shell('ms-settings:storagesense')).pack(side='bottom', fill='x', padx=unit(12), pady=(0, unit(12)))
        button(side, '開啟資源回收筒', lambda: self.shell('shell:RecycleBinFolder')).pack(side='bottom', fill='x', padx=unit(12), pady=unit(7))
        button(side, f'關於 · {VERSION}', self.about).pack(side='bottom', fill='x', padx=unit(12))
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
        for section, keys in NAVIGATION:
            header = tk.Label(nav_items, text=section, bg=NAV, fg='#c0adcc', font=(FONT, 9), anchor='w')
            header.pack(fill='x', padx=unit(16), pady=(unit(10), unit(2)))
            header.bind('<MouseWheel>', scroll_navigation)
            for key in keys:
                title = PAGES.get(key) or MODES[key][0]
                item = tk.Button(nav_items, text=title, anchor='w', padx=unit(15), bg=NAV, fg='#f0eaf5',
                                 bd=0, relief='flat', activebackground=NAV_HOVER, activeforeground='white',
                                 font=(FONT, 10, 'bold'), command=lambda mode=key: self.show(mode))
                item.pack(fill='x', padx=unit(10), ipady=unit(4), pady=1)
                item.bind('<MouseWheel>', scroll_navigation)
                self.nav[key] = item

        outer = tk.Frame(self.root, bg=BG, padx=unit(16 if self.compact else 22), pady=unit(10 if self.compact else 16))
        outer.pack(side='left', fill='both', expand=True)
        self.outer = outer
        main = tk.Frame(outer, bg=BG)
        self.scan_view = main
        top = ttk.Frame(main)
        top.pack(fill='x')
        ttk.Label(top, text='掃描範圍').pack(side='left', padx=(0, 8))
        ttk.Combobox(top, textvariable=self.scope, state='readonly', width=24,
                     values=['所有本機固定磁碟', *[path for path, _ in self.drive_list], '自訂資料夾']).pack(side='left')
        button(top, '選擇資料夾…', self.choose_folder).pack(side='left', padx=6)
        self.scan_button = button(top, '開始掃描', self.start_scan, True)
        self.scan_button.pack(side='left', padx=3)
        self.stop_button = button(top, '停止', self.stop)
        self.stop_button.pack(side='left', padx=3)
        self.stop_button.state(['disabled'])
        scope_info = ttk.Frame(main)
        scope_info.pack(fill='x', pady=(4, 10))
        self.fast_check = ttk.Checkbutton(scope_info, text='NTFS MFT 快掃（需要管理員）', variable=self.fast_scan)
        self.fast_check.pack(side='right', padx=(unit(8), 0))
        self.scope_path = ttk.Label(scope_info, foreground=MUTED, wraplength=unit(640))
        self.scope_path.pack(side='left', fill='x', expand=True)
        self.scope.trace_add('write', lambda *_: self.update_scope())
        self.update_scope()

        cards = tk.Frame(main, bg=BG)
        cards.pack(fill='x', pady=(0, 13))
        for index, title in enumerate(('已掃描檔案', '檔案總大小', '綠色：可以刪', '重複副本大小')):
            card = tk.Frame(cards, bg=PANEL, highlightbackground=LINE, highlightthickness=1,
                            padx=unit(12), pady=unit(3 if self.short_window else 7))
            card.grid(row=0, column=index, sticky='nsew', padx=(0, 7 if index < 3 else 0))
            cards.columnconfigure(index, weight=1, uniform='card')
            tk.Label(card, text=title, bg=PANEL, fg=MUTED, font=(FONT, 8), anchor='w').pack(fill='x')
            tk.Label(card, textvariable=self.metrics[index], bg=PANEL, fg=ACCENT, font=('Segoe UI', 15, 'bold'), anchor='w').pack(fill='x')

        heading = ttk.Frame(main)
        heading.pack(fill='x')
        self.title = tk.Label(heading, bg=BG, fg=INK, font=(FONT, TITLE, 'bold'), anchor='w')
        self.title.pack(side='left')
        self.breadcrumb = ttk.Label(heading, foreground=MUTED)
        self.breadcrumb.pack(side='left', padx=12)
        self.subtitle = ttk.Label(main, foreground=MUTED)
        self.subtitle.pack(fill='x', pady=(1, 7))

        self.tools = ttk.Frame(main)
        self.tools.pack(fill='x', pady=(0, 7))
        search = ttk.Entry(self.tools, textvariable=self.search, width=22)
        search.pack(side='left')
        search.bind('<Return>', lambda _: self.apply_filter())
        button(self.tools, '搜尋', self.apply_filter).pack(side='left', padx=(4, 4))
        self.back_button = button(self.tools, '↑ 上一層', self.back)
        self.back_button.pack(side='left', padx=(0, 9))
        if self.compact:
            self.criteria = ttk.Frame(main)
        else:
            self.criteria = ttk.Frame(self.tools)
            self.criteria.pack(side='left')
        self.export_button = button(self.tools, '匯出 CSV', self.export)
        self.export_button.pack(side='right')
        self.compare_button = button(main, '比對內容', self.start_compare, True)
        chart_height = 64 if self.short_window else 93 if self.compact else 112
        self.chart = tk.Canvas(main, height=unit(chart_height), bg=PANEL, highlightthickness=1, highlightbackground=LINE)
        self.chart.bind('<Configure>', lambda _: self.draw_chart())
        self.chart.bind('<Button-1>', self.chart_click)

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

        footer = ttk.Frame(main)
        footer.pack(side='bottom', fill='x')
        actions = ttk.Frame(footer)
        actions.pack(fill='x', pady=(6, 4))
        self.reveal_button = button(actions, '在總管中查看', self.open_selection)
        self.reveal_button.pack(side='left')
        self.recycle_button = button(actions, '預覽並移至資源回收筒…', self.preview)
        self.recycle_button.pack(side='left', padx=8)
        self.folder_button = button(actions, '查看此層檔案', self.open_folder_files)
        self.folder_button.pack(side='left')
        self.keep_button = button(actions, '查看保留副本', self.open_keep)
        self.keep_button.pack(side='left')
        self.references_button = button(actions, '查看引用清單', self.show_references)
        self.memory_button = button(actions, '虛擬記憶體設定…', lambda: self.shell('SystemPropertiesPerformance.exe'))
        self.next_button = button(actions, '下一頁', lambda: self.change_page(1))
        self.next_button.pack(side='right')
        ttk.Label(actions, textvariable=self.page_text, foreground=MUTED).pack(side='right', padx=7)
        self.prev_button = button(actions, '上一頁', lambda: self.change_page(-1))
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
            self.scope_path.configure(wraplength=max(1, length - self.fast_check.winfo_reqwidth() - unit(8)))
            for label in (self.subtitle, detail, status):
                label.configure(wraplength=length)

        main.bind('<Configure>', wrap_main)

    def update_scope(self):
        scope = self.scope.get()
        if scope == '自訂資料夾':
            label = self.selected_folder or '請選擇資料夾'
        else:
            roots = [path for path, fixed in self.drive_list if fixed] if scope == '所有本機固定磁碟' else [scope]
            labels = []
            for path in roots:
                try:
                    usage = shutil.disk_usage(path)
                    labels.append(f'{path}  可用 {pretty(usage.free)} / {pretty(usage.total)}')
                except OSError:
                    labels.append(f'{path}  無法讀取容量')
            label = '   ｜   '.join(labels) or '沒有可用的固定磁碟'
        self.scope_path.configure(text=label)

    def choose_folder(self):
        selected = filedialog.askdirectory(parent=self.root, initialdir=self.selected_folder or Path.home())
        if selected:
            self.selected_folder = selected
            self.scope.set('自訂資料夾')

    def shell(self, location):
        try:
            os.startfile(location)
        except OSError as error:
            messagebox.showerror('無法開啟', str(error), parent=self.root)

    def about(self):
        self.show('about')

    @property
    def result_db(self):
        return self.live_db if self.job == 'scan' else self.db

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

        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()

    def start_scan(self):
        if self.job:
            return
        scope = self.scope.get()
        if scope == '自訂資料夾':
            if not self.selected_folder:
                self.choose_folder()
            roots = [self.selected_folder] if self.selected_folder else []
        elif scope == '所有本機固定磁碟':
            roots = [path for path, fixed in self.drive_list if fixed]
        else:
            roots = [scope]
        if not roots:
            return
        fd, destination = tempfile.mkstemp(prefix='scan-', suffix='.sqlite', dir=self.index_directory)
        os.close(fd)
        self.pending_database = Path(destination)
        self.scan_started = time.monotonic()
        self.last_live_refresh = 0
        self.scan_method = '正在準備掃描'
        fast = self.fast_scan.get()
        self.folder = None
        self.metrics[0].set('0')
        self.metrics[1].set(pretty(0))
        self.metrics[2].set('—')
        self.metrics[3].set('—')
        methods = {}

        def stage(root, message, selected):
            if selected:
                methods[root] = message
            self.events.put(('scan_stage', (root, message, selected)))

        def task():
            connection = engine.connect(destination)
            try:
                result = engine.scan(connection, roots, self.cancel, self.report, (self.index_directory,),
                                     live=True, fast=fast, stage=stage)
                return *result, self.cancel.is_set(), ', '.join(roots), methods
            finally:
                connection.close()
        self.launch('scan', '正在準備掃描…', task)
        self.fast_check.state(['disabled'])
        self.show('all' if self.mode == 'overview' else self.mode)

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
        self.launch('compare', f'正在比對 {pretty(minimum)} 以上的檔案…', task)

    def report(self, *data):
        self.events.put(('progress', data))

    def stop(self):
        self.cancel.set()
        self.stop_button.state(['disabled'])
        self.status.set('正在停止目前作業…')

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
                        f'第 {self.page + 1} 頁 · 計算筆數中…' if rows or self.page else '')
                    self.render_view(columns, rows, chart, preserve, label)
                continue
            if event == 'count':
                token, key, total = value
                self.page_count = (key, total)
                if token == self.view_token:
                    self.loading_count = False
                    self.page_text.set(self.count_label(total))
                continue
            if event == 'cards':
                self.metrics[2].set(pretty(value))
                continue
            if event == 'scan_stage':
                root, message, selected = value
                if selected:
                    self.scan_method = message
                if not self.cancel.is_set():
                    self.status.set(f'{root} · {message}')
            elif event == 'progress':
                if self.cancel.is_set():
                    continue
                first, second, third, path = value
                if self.job == 'scan':
                    self.metrics[0].set(f'{first:,}')
                    self.metrics[1].set(pretty(second))
                    now = time.monotonic()
                    rate = first / max(1, now - self.scan_started)
                    self.status.set(f'{self.scan_method} · {rate:,.0f} 檔／秒 · 略過 {third:,} 項 · {path}')
                    if self.live_db is None:
                        self.live_db = engine.connect(self.pending_database.resolve().as_uri() + '?mode=ro')
                        self.live_db.execute('PRAGMA busy_timeout=50')
                    if (now - self.last_live_refresh >= 0.65 and not self.page and not self.table.selection()
                            and self.mode not in {'models', 'dupes', 'growth', 'plan'}):
                        self.last_live_refresh = now
                        self.refresh(preserve_scroll=True)
                elif self.job == 'compare':
                    self.status.set(f'比對中 · 檢查 {first:,} 筆 · 確認 {second:,} 組 · {path}')
                elif self.job == 'cleanup':
                    self.status.set(f'正在處理 {first:,} / {second:,} · {path}')
                elif self.job == 'plan':
                    self.status.set(f'正在確認候選檔案 {first:,} / {second:,} · 已湊到 {pretty(third)} · {path}')
            else:
                self.finished(event, value)
        if self.closing and (self.worker is None or not self.worker.is_alive()):
            if self.live_db is not None:
                self.live_db.close()
            if self.db is not None:
                self.db.close()
            self.models_db.close()
            self.root.destroy()
        else:
            self.root.after(80, self.poll)

    def finished(self, event, value):
        job, self.job = self.job, None
        self.progress.stop()
        self.stop_button.state(['disabled'])
        self.scan_button.state(['!disabled'])
        if job == 'scan':
            self.fast_check.state(['!disabled'])
            if self.live_db is not None:
                self.live_db.close()
                self.live_db = None
            if event == 'done':
                if self.db is not None:
                    self.db.close()
                    remove_database(self.database)
                self.database = self.pending_database
                self.db = engine.connect(self.database)
                self.db.execute('PRAGMA journal_mode=WAL')
                self.count, self.total, self.skipped, stopped, scope, methods = value
                self.dupe_summary, self.dupe_issues = None, []
                self.baseline_info = self.plan_info = None
                self.scan_date, self.partial = time.time_ns(), stopped
                label = '掃描已停止，顯示部分結果' if stopped else '掃描完成'
                elapsed = time.monotonic() - self.scan_started
                modes = ' ｜ '.join(f'{root} {method}' for root, method in methods.items()) or scope
                self.status.set(f'{label} · {elapsed:.1f} 秒 · 略過 {self.skipped:,} 項 · {modes}')
                self.scan_scope = scope
                self.remember_scan()
            else:
                remove_database(self.pending_database)
                self.folder = None
                self.show(self.mode)
        elif job == 'compare' and event == 'done':
            self.dupe_summary = value[:4]
            self.dupe_issues = value[4]
            self.plan_info = None
            checked, groups, logical, skipped = self.dupe_summary
            self.status.set(f'比對完成 · 檢查 {checked:,} 筆 · {groups:,} 組 · 副本大小 {pretty(logical)} · 略過 {skipped:,} 項')
            self.page = 0
        elif job == 'export' and event == 'done':
            self.status.set(f'已匯出 {value[0]:,} 筆 · {value[1]}')
        elif job == 'save' and event == 'done':
            self.status.set(f'已儲存空間基準 · {value}')
        elif job == 'growth' and event == 'done':
            self.baseline_info = value
            self.status.set(f'已比對基準 · {value[1]:,} 筆大小不同或新出現')
            self.page = 0
        elif job == 'plan' and event == 'done':
            self.plan_info = value
            self.status.set(f'清理計畫已產生 · {value[3]:,} 筆待確認 · {value[4]:,} 筆資格或容量無法確認')
            self.page = 0
        elif job == 'models' and event == 'done':
            self.model_summary = value
            try:
                (self.index_directory / 'model-audit.json').write_text(json.dumps(
                    {'time': time.time(), 'summary': list(value[:4]), 'models': self.model_roots,
                     'workflows': self.workflow_roots}, ensure_ascii=False), encoding='utf-8')
            except OSError:
                pass
            self.status.set(f'模型 {value[0]:,} 個 · 工作流或 PNG {value[1]:,} 個 · 找不到的引用 {value[2]:,} 個 · 略過 {value[3]:,} 個')
            self.page = 0
        elif job == 'cleanup' and event == 'done':
            moved, removed_bytes, errors = value
            self.count -= moved
            self.total -= removed_bytes
            if moved:
                self.dupe_summary, self.dupe_issues = None, []
                self.plan_info = self.baseline_info = None
            self.update_scope()
            self.status.set(f'已移至資源回收筒 {moved:,} 筆 · 未移動 {len(errors):,} 筆。可從資源回收筒復原。')
            if errors:
                messagebox.showinfo('未移動的檔案', '\n\n'.join(errors[:8]), parent=self.root)
            self.page = 0
        if event == 'cancelled':
            self.status.set('已停止作業。')
        elif event == 'error':
            self.status.set('作業中止，請檢查錯誤訊息。')
            messagebox.showerror('作業中止', value, parent=self.root)
        self.update_cards()
        self.refresh()

    def remember_scan(self):
        meta = {'database': self.database.name, 'count': self.count, 'total': self.total, 'skipped': self.skipped,
                'date': self.scan_date, 'partial': self.partial, 'scope': getattr(self, 'scan_scope', ''),
                'choice': self.scope.get(), 'folder': self.selected_folder}
        try:
            (self.index_directory / 'last-scan.json').write_text(json.dumps(meta, ensure_ascii=False), encoding='utf-8')
        except OSError:
            pass

    def restore_scan(self):
        """Show the previous scan right away; a new scan only starts when the user asks."""
        try:
            meta = json.loads((self.index_directory / 'last-scan.json').read_text(encoding='utf-8'))
            database = self.index_directory / meta['database']
            if not database.is_file():
                return
            connection = engine.connect(database)
        except (OSError, ValueError, KeyError, sqlite3.Error):
            return
        try:
            columns = {row[1] for row in connection.execute('PRAGMA table_info(files)')}
            if 'what' not in columns:
                raise sqlite3.Error('older index format')
            connection.execute('PRAGMA journal_mode=WAL')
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
        if meta.get('choice') in ('所有本機固定磁碟', '自訂資料夾', *[path for path, _ in self.drive_list]):
            self.scope.set(meta['choice'])
        if groups:
            self.dupe_summary = (0, groups, reclaim, 0)
        when = datetime.fromtimestamp(self.scan_date / 1e9).strftime('%Y-%m-%d %H:%M')
        state = '（部分結果）' if self.partial else ''
        self.status.set(f'顯示 {when} 的掃描結果{state} · {self.scan_scope} · 要更新請按「開始掃描」。')
        self.update_cards()

    def restore_models(self):
        try:
            meta = json.loads((self.index_directory / 'model-audit.json').read_text(encoding='utf-8'))
            self.model_summary = (*meta['summary'], [])
            self.model_roots, self.workflow_roots = meta.get('models', []), meta.get('workflows', [])
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def update_cards(self):
        if self.db is None:
            for metric in self.metrics:
                metric.set('—')
            return
        self.metrics[0].set(f'{self.count:,}')
        self.metrics[1].set(pretty(self.total))
        self.metrics[2].set('計算中…')
        uri = self.database.resolve().as_uri() + '?mode=ro'

        def work():
            connection = engine.connect(uri)
            try:
                self.events.put(('cards', connection.execute(
                    'SELECT coalesce(sum(size), 0) FROM files WHERE advice=?', (verdict.GREEN,)).fetchone()[0]))
            except sqlite3.Error:
                pass
            finally:
                connection.close()

        threading.Thread(target=work, daemon=True).start()
        self.metrics[3].set(pretty(self.dupe_summary[2]) if self.dupe_summary else '—')

    def close(self):
        if self.job:
            self.cancel.set()
            self.closing = True
            self.root.withdraw()
        else:
            if self.db is not None:
                self.db.close()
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
                messagebox.showerror('門檻無效', '請輸入大於 0 且不超過 100,000 的 GB 數字，可用小數，例如 0.5 代表 500 MB。', parent=self.root)
            return None

    def old_days(self, quiet=False):
        try:
            value = int(self.days.get())
            if not 1 <= value <= 36500:
                raise ValueError
            return value
        except ValueError:
            if not quiet:
                messagebox.showerror('天數無效', '請輸入 1 至 36,500 的整數。', parent=self.root)
            return None

    def page_for(self, mode):
        if mode not in self.pages:
            factory = {'quick': devpages.QuickClean, 'projects': devpages.ProjectArtifacts, 'ai': aipage.AiModels,
                       'about': AboutPage}[mode]
            self.pages[mode] = factory(self.outer, self)
        return self.pages[mode]

    def show(self, mode, *, folder=None, kind=None, age=None):
        for key, widget in self.nav.items():
            widget.configure(bg=NAV_HOVER if key == mode else NAV)
        if mode in PAGES:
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
        self.page = 0
        self.sort = ('rank', False) if mode == 'plan' else ('delta', True) if mode == 'growth' else ('size', True)
        self.search.set('')
        self.query_text = ''
        title, subtitle = MODES[mode]
        self.title.configure(text=title)
        self.subtitle.configure(text=subtitle)
        for child in self.criteria.winfo_children():
            child.destroy()
        self.compare_button.pack_forget()
        self.chart.pack_forget()
        if mode in ('large', 'dupes', 'old'):
            label, variable = (('至少幾天', self.days) if mode == 'old' else ('最小 GB', self.large_threshold)
                               if mode == 'large' else ('最小 GB', self.threshold))
            ttk.Label(self.criteria, text=label).pack(side='left', padx=(0, 4))
            entry = ttk.Entry(self.criteria, textvariable=variable, width=7)
            entry.pack(side='left')
            entry.bind('<Return>', lambda _: self.start_compare() if mode == 'dupes' else self.apply_filter())
            if mode == 'dupes':
                self.compare_button.pack(in_=self.criteria, side='left', padx=6)
            else:
                button(self.criteria, '套用', self.apply_filter).pack(side='left', padx=4)
        if mode == 'overview':
            self.chart.pack(fill='x', pady=(0, 8), before=self.table_frame)
        if mode == 'growth':
            button(self.criteria, '儲存本次基準…', self.save_baseline).pack(side='left', padx=(0, 5))
            button(self.criteria, '載入並比對基準…', self.load_baseline, True).pack(side='left')
        if mode == 'plan':
            ttk.Combobox(self.criteria, textvariable=self.plan_volume, width=5, state='readonly',
                         values=[path for path, _ in self.drive_list]).pack(side='left')
            ttk.Label(self.criteria, text='要清出（GB）').pack(side='left', padx=5)
            ttk.Entry(self.criteria, textvariable=self.target, width=6).pack(side='left')
            button(self.criteria, '產生計畫', self.make_plan, True).pack(side='left', padx=6)
        if mode in ('large', 'all', 'downloads', 'old', 'dupes'):
            ttk.Label(self.criteria, text='顯示').pack(side='left', padx=(10, 4))
            select = ttk.Combobox(self.criteria, textvariable=self.verdict_filter, state='readonly', width=11,
                                  values=VERDICT_FILTERS)
            select.pack(side='left')
            select.bind('<<ComboboxSelected>>', lambda _: self.apply_filter())
            for advice, (color, background) in VERDICT_COLORS.items():
                tk.Label(self.criteria, text=f' ● {advice} ', fg=color, bg=background, font=(FONT, 8, 'bold')).pack(side='left', padx=(6, 0))
        if mode == 'models':
            button(self.criteria, '範圍與比對…', self.model_scope, True).pack(side='left', padx=(0, 6))
            select = ttk.Combobox(self.criteria, textvariable=self.model_filter, state='readonly', width=15,
                                  values=('全部結果', '有直接引用', '同名待核對', '未找到直接引用', '引用檔未找到', '缺工作流證據'))
            select.pack(side='left')
            select.bind('<<ComboboxSelected>>', lambda _: self.apply_filter())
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
        self.status.set('正在偵測本機的 ComfyUI、Stability Matrix 與共享模型資料夾…')
        found_models, found_workflows = comfy.discover([path for path, fixed in self.drive_list if fixed])
        if found_models and found_workflows:
            self.start_model_audit(found_models, found_workflows)
        else:
            self.status.set('沒有自動找到 ComfyUI。按「範圍與比對」手動加入模型和工作流資料夾。')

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
            columns = [('path', '路徑', 450), ('reason', '略過原因', 460)]
            query = 'SELECT path, reason FROM issues'
            if self.dupe_issues and self.job != 'scan':
                groups = ','.join('(?,?)' for _ in self.dupe_issues)
                query = f'WITH errors(path,reason) AS (VALUES {groups}) SELECT * FROM ({query} UNION ALL SELECT * FROM errors)'
                values.extend(value for path, reason in self.dupe_issues for value in (path, f'比對 · {reason}'))
            if search:
                query = f'SELECT * FROM ({query}) WHERE instr(lower(path || reason), ?) > 0'
                values.append(search)
            return columns, query + ' ORDER BY path', values
        if mode == 'models':
            columns = [('name', '模型或引用檔名', 270), ('status', '引用狀態', 130), ('size', '大小', 110),
                       ('refs', '文件數', 80), ('path', '位置', 320)]
            if self.model_filter.get() != '全部結果':
                where.append('status=?')
                values.append(self.model_filter.get())
            if search:
                where.append("instr(lower(path || ' ' || name || ' ' || workflows), ?) > 0")
                values.append(search)
            return columns, self.sorted_query('SELECT * FROM models', where, key, descending, columns, 'id'), values
        if mode == 'overview':
            columns = [('path', '資料夾或磁碟', 615), ('size', '檔案總大小', 157), ('count', '檔案數', 110)]
            where.append('parent IS ?')
            values.append(self.folder)
            if search:
                where.append('instr(lower(path), ?) > 0')
                values.append(search)
            return columns, self.sorted_query('SELECT * FROM folders', where, key, descending, columns, 'path'), values
        cutoffs = [int((time.time() - days * engine.DAY) * 1_000_000_000) for days in (30, 90, 365)]
        bins = 'CASE WHEN mtime > ? THEN 0 WHEN mtime > ? THEN 1 WHEN mtime > ? THEN 2 ELSE 3 END'
        if mode in ('types', 'age'):
            group = 'kind' if mode == 'types' else 'age'
            label = '檔案類型' if mode == 'types' else '最後修改距今'
            columns = [(group, label, 530), ('size', '檔案總大小', 165), ('count', '檔案數', 130)]
            source = 'files' if mode == 'types' else f'(SELECT size, {bins} AS age FROM files)'
            if mode == 'age':
                values.extend(cutoffs)
            elif search:
                where.append('instr(lower(kind), ?) > 0')
                values.append(search)
            query = f'SELECT {group}, sum(size) AS size, count(*) AS count FROM {source}'
            query += self.where_sql(where) + f' GROUP BY {group}'
            return columns, self.sorted_query(query, [], key, descending, columns, group), values

        columns = FILE_COLUMNS.copy()
        base = 'SELECT f.* FROM files f'
        if mode == 'dupes':
            base = 'SELECT f.*, d.digest, d.reclaim FROM files f JOIN duplicates d ON f.id=d.id'
            columns = [('digest', '比對組別', 107), *columns, ('reclaim', '整組副本大小', 122)]
        elif mode == 'large':
            where.append('size >= ?')
            values.append(self.minimum(quiet=True, variable=self.large_threshold) or engine.GIB // 2)
        elif mode == 'old':
            where.append('mtime <= ?')
            values.append(int((time.time() - (self.old_days(quiet=True) or 365) * engine.DAY) * 1_000_000_000))
        elif mode == 'downloads':
            # Range scans on the indexed path column; instr() over every row took seconds.
            roots = self.download_roots()
            ranges = ' OR '.join('(path >= ? AND path < ?)' for _ in roots) or '0'
            base = f'WITH f AS MATERIALIZED (SELECT * FROM files WHERE {ranges}) SELECT f.* FROM f'
            for root in roots:
                prefix = root.rstrip(os.sep) + os.sep
                values.extend((prefix, prefix[:-1] + chr(ord(os.sep) + 1)))
        elif mode == 'growth':
            base = 'SELECT f.*, g.previous, g.delta, g.change FROM files f JOIN growth g ON f.id=g.id'
            columns = [('change', '變化', 95), ('delta', '增減大小', 110), ('previous', '之前大小', 100), *columns]
        elif mode == 'plan':
            base = 'SELECT f.*, p.rank, p.estimate, p.action, p.keep FROM files f JOIN plan p ON f.id=p.id'
            columns = [('rank', '順序', 70), ('action', '候選來源', 100), ('estimate', '預估位元組', 115), *columns]
        if self.file_folder is not None:
            where.append('folder=?')
            values.append(self.file_folder)
        if self.type_filter is not None:
            where.append('kind=?')
            values.append(self.type_filter)
        if self.age_filter is not None:
            where.append(f'({bins}) = ?')
            values.extend([*cutoffs, self.age_filter])
        choice = self.verdict_filter.get()
        if choice != '全部' and mode in ('large', 'all', 'downloads', 'old', 'dupes'):
            where.append('advice=?')
            values.append(choice.removeprefix('只看'))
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
        for row in connection.execute('''SELECT path FROM folders WHERE parent IS NULL OR parent IN
                                         (SELECT path FROM folders WHERE parent IS NULL)'''):
            if Path(row[0]).name.lower() in ('download', 'downloads', '下載') and row[0] not in roots:
                roots.append(row[0])
                self.download_sources.append(f'{row[0]}（磁碟根目錄）')
        return roots

    @staticmethod
    def where_sql(where):
        return ' WHERE ' + ' AND '.join(where) if where else ''

    def sorted_query(self, base, where, key, descending, columns, tie, prefix=''):
        key = key if any(key == column[0] for column in columns) else columns[0][0]
        return base + self.where_sql(where) + f' ORDER BY {prefix}{key} {"DESC" if descending else "ASC"}, {tie}'

    def sort_by(self, key):
        old_key, old_direction = self.sort
        self.sort = (key, not old_direction if old_key == key else key in ('size', 'count', 'mtime', 'reclaim'))
        self.page = 0
        self.refresh()

    def formatted(self, key, value, export=False):
        if key in ('size', 'reclaim'):
            return value if export else pretty(value)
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
        if key == 'age':
            return AGE_LABELS[value]
        if key == 'advice' and not export and value in VERDICT_COLORS:
            return f'● {value}'
        if key == 'what' and value is None:
            return ''
        if export and isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
            return "'" + value
        return value

    def refresh(self, preserve_scroll=False):
        context = self.folder if self.mode == 'overview' else self.file_folder or self.type_filter
        if self.age_filter is not None:
            context = AGE_LABELS[self.age_filter]
        self.breadcrumb.configure(text=context or '')
        self.back_button.state(['!disabled'] if context is not None else ['disabled'])
        self.folder_button.state(['!disabled'] if self.mode == 'overview' and self.folder else ['disabled'])
        if self.mode == 'plan':
            if not self.keep_button.winfo_manager():
                self.keep_button.pack(side='left', padx=(0, 6))
        else:
            self.keep_button.pack_forget()
        if self.mode == 'models':
            if not self.references_button.winfo_manager():
                self.references_button.pack(side='left', padx=(0, 6))
        else:
            self.references_button.pack_forget()
        subtitle = MODES[self.mode][1]
        if self.mode == 'growth' and self.baseline_info and self.job != 'scan':
            captured, _, grown, smaller = self.baseline_info
            subtitle = f'基準 {date(captured)} · 新增或增大 {pretty(grown)} · 縮小 {pretty(-smaller)} · 僅統計本次讀得到的檔案'
        elif self.mode == 'plan':
            if self.plan_info and self.job != 'scan':
                volume, target, total, _, _ = self.plan_info
                gap = f' · 尚差 {pretty(target - total)}' if total < target else ' · 已達目標'
                subtitle = f'{volume} 目標清出 {pretty(target)} · 候選合計 {pretty(total)}{gap} · 移到資源回收筒後，要清空回收筒才會真的釋出空間'
            elif not self.dupe_summary:
                subtitle = '先從已知快取找候選。完成「重複檔案」比對後，也可納入已確認的副本。'
        elif self.mode == 'downloads' and self.result_db is not None:
            self.download_roots()
            sources = '、'.join(getattr(self, 'download_sources', [])) or '這次掃描沒有包含下載資料夾'
            subtitle = f'包含：{sources}。瀏覽器若另外設定下載位置，也會一起列入。'
        elif self.mode == 'models' and self.model_summary:
            models, workflows, missing, skipped, _ = self.model_summary
            subtitle = f'模型 {models:,} · 工作流或 PNG {workflows:,} · 找不到的引用 {missing:,} · 略過 {skipped:,}'
        self.subtitle.configure(text=subtitle)
        connection = self.models_db if self.mode == 'models' else self.result_db
        for widget in (self.compare_button, self.export_button):
            widget.state(['!disabled'] if connection is not None and not self.job else ['disabled'])
        columns, statement, values = self.query()
        chart_data = []
        rows = []
        live = self.job == 'scan' and self.mode != 'models'
        if connection is not None and not live and self.mode != 'models':
            self.load_view(columns, statement, values, preserve_scroll)
            return
        if connection is not None:
            if live:
                deadline = time.monotonic() + (0.06 if preserve_scroll else 0.2)
                connection.set_progress_handler(lambda: time.monotonic() >= deadline, 4000)
            try:
                rows = connection.execute(statement + ' LIMIT ? OFFSET ?', (*values, PAGE + 1, self.page * PAGE)).fetchall()
                if self.mode == 'overview':
                    chart_data = connection.execute('SELECT * FROM folders WHERE parent IS ? AND size > 0 ORDER BY size DESC LIMIT 12', (self.folder,)).fetchall()
            except sqlite3.OperationalError as error:
                if not live or error.sqlite_errorcode not in (sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                if preserve_scroll:
                    return
            finally:
                if live:
                    connection.set_progress_handler(None, 0)
        self.render_view(columns, rows, chart_data, preserve_scroll,
                         self.page_label(connection, statement, values, live=live) if rows or self.page else '')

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
            self.table.insert('', 'end', values=['載入中…', *([''] * (len(columns) - 1))])
            self.page_text.set('載入中…')
            self.detail.set('')
        uri = self.database.resolve().as_uri() + '?mode=ro'
        mode, folder, page = self.mode, self.folder, self.page
        count_key = (statement, tuple(values), self.scan_date, self.count)
        cached = self.page_count[1] if self.page_count[0] == count_key else None

        def work():
            connection = engine.connect(uri)
            self.view_connection = connection
            try:
                rows = connection.execute(statement + ' LIMIT ? OFFSET ?', (*values, PAGE + 1, page * PAGE)).fetchall()
                chart = connection.execute('SELECT * FROM folders WHERE parent IS ? AND size > 0 ORDER BY size DESC LIMIT 12',
                                           (folder,)).fetchall() if mode == 'overview' else []
                self.events.put(('view', (token, columns, rows, chart, preserve_scroll)))
                if cached is None and (rows or page):
                    total = connection.execute(f'SELECT count(*) FROM ({statement})', values).fetchone()[0]
                    self.events.put(('count', (token, count_key, total)))
            except sqlite3.Error:
                pass  # interrupted by a newer view, or the index was replaced by a new scan
            finally:
                if self.view_connection is connection:
                    self.view_connection = None
                connection.close()

        self.loading_count = cached is None
        threading.Thread(target=work, daemon=True).start()

    def render_view(self, columns, rows, chart_data, preserve_scroll, page_label):
        if (preserve_scroll and rows[:PAGE] == list(self.rows.values()) and chart_data == self.chart_data
                and (len(rows) > PAGE) == self.next_button.instate(['!disabled'])):
            return
        horizontal, vertical = self.table.xview()[0], self.table.yview()[0]
        self.table.delete(*self.table.get_children())
        self.rows.clear()
        self.table['columns'] = [key for key, _, _ in columns]
        for key, label, width in columns:
            arrow = (' ▼' if self.sort[1] else ' ▲') if key == self.sort[0] and self.mode != 'issues' else ''
            command = (lambda field=key: self.sort_by(field)) if self.mode != 'issues' else ''
            self.table.heading(key, text=label + arrow, anchor='w', command=command)
            self.table.column(key, width=px(self.root, width), minwidth=px(self.root, 60), stretch=key in {'path', 'folder', 'reason'},
                              anchor='e' if key in {'size', 'count', 'reclaim'} else 'w')
        for index, row in enumerate(rows[:PAGE]):
            tags = ('stripe',) if index % 2 else ()
            if 'advice' in row.keys() and row['advice'] in VERDICT_COLORS:
                tags = (row['advice'],)
            elif self.mode == 'models' and row['status'] in MODEL_COLORS:
                tags = (MODEL_COLORS[row['status']],)
            iid = self.table.insert('', 'end', values=[self.formatted(key, row[key]) for key, _, _ in columns], tags=tags)
            self.rows[iid] = row
        self.table.yview_moveto(vertical if preserve_scroll else 0)
        if preserve_scroll:
            self.table.xview_moveto(horizontal)
        self.next_button.state(['!disabled'] if len(rows) > PAGE else ['disabled'])
        self.prev_button.state(['!disabled'] if self.page else ['disabled'])
        self.page_text.set(page_label)
        self.chart_data = chart_data
        self.draw_chart()
        if not rows:
            empty = '開始掃描後，結果會顯示在這裡。' if self.db is None else '目前沒有符合條件的項目。'
            if self.job == 'scan' and self.mode != 'models':
                empty = '掃描中，目前還沒有符合這個檢視的項目。'
            elif self.mode == 'dupes' and self.db is not None and self.dupe_summary is None:
                empty = '設定最小 GB，再按「比對內容」。'
            elif self.mode == 'models' and self.model_summary is None:
                empty = '正在自動偵測 ComfyUI；沒找到時請按「範圍與比對」選擇模型和工作流資料夾。'
            self.empty_text = empty
        self.describe_selection()

    def page_label(self, connection, statement, values, live=False):
        """'3 / 100 頁'. The total is counted once per query, with a time limit on huge filters."""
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
            return f'第 {self.page + 1} 頁'
        pages = max(1, math.ceil(total / PAGE))
        return f'{self.page + 1} / {pages:,} 頁 · 共 {total:,} 筆'

    def draw_chart(self):
        unit = lambda size: px(self.root, size)
        self.chart.delete('all')
        self.chart_paths.clear()
        self.chart.create_text(unit(12), unit(11), text='資料夾佔用前 12 名 · 點選矩形進入', anchor='nw', fill=MUTED, font=(FONT, 9))
        if not self.chart_data:
            return
        width = self.chart.winfo_width() - unit(12)
        height = self.chart.winfo_height() - unit(38)
        if width < unit(60) or height < unit(18):
            return
        colors = ('#694b88', '#437b76', '#876b9e', '#546780', '#906d58', '#5c7567')

        def tiles(rows, x, y, w, h, index):
            if len(rows) == 1:
                row = rows[0]
                tag = f'tile{index}'
                self.chart_paths[tag] = row['path']
                self.chart.create_rectangle(x, y, x + w, y + h, fill=colors[index % len(colors)], outline='white', tags=(tag,))
                label = Path(row['path']).name or row['path']
                if w > unit(54) and h > unit(16):
                    chars = max(3, int((w - unit(12)) / unit(12 if any(ord(char) > 127 for char in label) else 7)))
                    short = label[:chars - 1] + '…' if len(label) > chars else label
                    self.chart.create_text(x + unit(6), y + unit(5), text=short, anchor='nw', fill='white', font=(FONT, 9, 'bold'), tags=(tag,))
                    if w > unit(82) and h > unit(37):
                        self.chart.create_text(x + unit(6), y + unit(22), text=pretty(row['size']), anchor='nw', fill='white', font=('Segoe UI', 9), tags=(tag,))
                return
            total = sum(row['size'] for row in rows)
            split = 1
            left = rows[0]['size']
            while split < len(rows) - 1 and left + rows[split]['size'] / 2 < total / 2:
                left += rows[split]['size']
                split += 1
            ratio = left / total
            if w >= h:
                tiles(rows[:split], x, y, w * ratio, h, index)
                tiles(rows[split:], x + w * ratio, y, w * (1 - ratio), h, index + split)
            else:
                tiles(rows[:split], x, y, w, h * ratio, index)
                tiles(rows[split:], x, y + h * ratio, w, h * (1 - ratio), index + split)

        tiles(self.chart_data, unit(6), unit(32), width, height, 0)

    def chart_click(self, _):
        for tag in self.chart.gettags('current'):
            if tag in self.chart_paths:
                self.folder = self.chart_paths[tag]
                self.show('overview')
                return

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
            outline = f"{row['advice']} · {row['what']}：{row['reason']}\n{row['path']}"
            if 'keep' in row.keys() and row['keep']:
                outline += f"\n建議保留：{row['keep']}"
            system_file = row['name'].lower() if len(Path(row['path']).parts) == 2 else ''
            if system_file in ('pagefile.sys', 'hiberfil.sys'):
                try:
                    report = memory.read()
                    outline = f"{row['advice']} · {row['what']}\n" + (
                        memory.describe(report, row['size']) if system_file == 'pagefile.sys'
                        else memory.describe_hibernate(report, row['size']))
                except OSError as error:
                    outline += f'\n無法讀取記憶體資訊：{error}'
                if system_file == 'pagefile.sys' and not self.memory_button.winfo_manager():
                    self.memory_button.pack(side='left', padx=(6, 0))
            self.detail.set(outline)
        elif len(rows) == 1 and self.mode == 'issues':
            self.detail.set(f"{rows[0]['reason']}\n{rows[0]['path']}")
        elif len(rows) == 1 and self.mode == 'models':
            row = rows[0]
            newer = f"\n同資料夾較高版本檔名：{row['newer']}" if row['newer'] else ''
            self.detail.set(f"{row['reason']}\n{row['path']}{newer}")
        elif len(rows) > 1 and files:
            self.detail.set(f"已選取 {len(rows):,} 筆，共 {pretty(sum(row['size'] for row in rows))}。")
        else:
            self.detail.set('' if self.rows else self.empty_text)

    def open_selection(self):
        rows = self.selection()
        if rows and 'path' in rows[0].keys():
            try:
                windows.reveal(rows[0]['path'], self.mode == 'overview')
            except OSError as error:
                messagebox.showerror('無法開啟路徑', str(error), parent=self.root)

    def open_keep(self):
        rows = self.selection()
        if len(rows) == 1 and 'keep' in rows[0].keys() and rows[0]['keep']:
            try:
                windows.reveal(rows[0]['keep'])
            except OSError as error:
                messagebox.showerror('無法開啟路徑', str(error), parent=self.root)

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
                                            filetypes=[('CSV 檔案', '*.csv')], initialfile='disk-inspector.csv')
        if not path:
            return
        columns, sql, values = self.query()
        keys = [key for key, _, _ in columns]
        disk_path = self.models_database if self.mode == 'models' else self.database
        extras = ['path', 'reason'] if 'advice' in keys else []
        if self.mode == 'models':
            extras = ['workflows', 'newer', 'reason']
        elif self.mode == 'plan':
            extras.append('keep')
        labels = {'path': '完整路徑', 'reason': '建議原因', 'workflows': '引用的工作流', 'newer': '較高版本檔名', 'keep': '建議保留位置'}

        def task():
            connection = engine.connect(disk_path)
            pending = None
            try:
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8-sig', newline='', suffix='.tmp',
                                                 dir=Path(path).parent, delete=False) as file:
                    pending = Path(file.name)
                    writer = csv.writer(file)
                    writer.writerow([label + ('（位元組）' if key in ('size', 'reclaim', 'delta', 'previous', 'estimate') else '') for key, label, _ in columns]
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

        self.launch('export', '正在匯出此檢視的所有結果…', task)

    def save_baseline(self):
        if self.job or self.db is None:
            return
        if self.partial:
            messagebox.showinfo('掃描未完成', '請完成掃描再儲存空間基準。', parent=self.root)
            return
        destination = filedialog.asksaveasfilename(parent=self.root, defaultextension='.diskscan',
                                                  filetypes=[('空間基準', '*.diskscan')],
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

        self.launch('save', '正在儲存檔案路徑和大小…', task)

    def load_baseline(self):
        if self.job or self.db is None:
            return
        if self.partial:
            messagebox.showinfo('掃描未完成', '請完成掃描再比對空間基準。', parent=self.root)
            return
        source = filedialog.askopenfilename(parent=self.root, filetypes=[('空間基準', '*.diskscan')])
        if not source:
            return

        def task():
            connection = engine.connect(self.database)
            try:
                return engine.compare_baseline(connection, source, self.cancel)
            finally:
                connection.close()

        self.launch('growth', '正在核對基準與本次掃描…', task)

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

        self.launch('plan', f'正在估算 {volume} 的候選空間…', task)

    def model_scope(self):
        if self.job:
            return
        dialog = tk.Toplevel(self.root)
        dialog.title('ComfyUI 模型與工作流範圍')
        dialog.transient(self.root)
        width, height = fit_window(dialog, 760, 480)
        dialog.geometry(f'{width}x{height}')
        panel = ttk.Frame(dialog, padding=16)
        panel.pack(fill='both', expand=True)
        models, workflows = self.model_roots.copy(), self.workflow_roots.copy()

        def area(title, subtitle, paths):
            ttk.Label(panel, text=title, font=(FONT, 12, 'bold')).pack(anchor='w', pady=(8, 0))
            ttk.Label(panel, text=subtitle, wraplength=width - px(dialog, 48)).pack(anchor='w')
            row = ttk.Frame(panel)
            row.pack(fill='both', expand=True, pady=(5, 4))
            items = tk.Listbox(row, height=4, font=(FONT, BODY), exportselection=False, bg=PANEL, fg=INK)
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

            button(controls, '新增資料夾…', add).pack(fill='x', pady=(0, 4))
            button(controls, '移除選取的範圍', remove).pack(fill='x')
            redraw()
            return redraw

        redraw_models = area('模型資料夾', '加入 ComfyUI 的 models 與 extra_model_paths.yaml 裡使用的共享目錄。', models)
        redraw_workflows = area('工作流資料夾', '加入 user/default/workflows、其他專案資料夾，以及要核對的輸出 PNG 所在位置。', workflows)
        footer = ttk.Frame(panel)
        footer.pack(fill='x', pady=(10, 0))

        def run():
            if not models or not workflows:
                messagebox.showinfo('缺少範圍', '模型和工作流各要有至少一個資料夾。', parent=dialog)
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
                messagebox.showinfo('未找到常見路徑', '可用「新增資料夾」加入安裝位置。', parent=dialog)

        button(footer, '比對引用', run, True).pack(side='right')
        button(footer, '取消', dialog.destroy).pack(side='right', padx=8)
        button(footer, '偵測本機 ComfyUI', discover).pack(side='left', padx=(0, 6))
        if self.model_summary and self.model_summary[4]:
            button(footer, '上次略過的項目…', lambda: self.text_dialog(
                '工作流比對略過的項目', '\n\n'.join(f'{path}\n{reason}' for path, reason in self.model_summary[4]), dialog)).pack(side='left')
        dialog.bind('<Escape>', lambda _: dialog.destroy())
        dialog.grab_set()

    def start_model_audit(self, models, workflows):
        if self.job:
            return
        self.model_roots, self.workflow_roots = models, workflows
        self.model_filter.set('全部結果')
        self.show('models')

        def task():
            connection = engine.connect(self.models_database)
            try:
                return comfy.audit(connection, models, workflows, self.cancel)
            finally:
                connection.close()

        self.launch('models', '正在讀取模型名稱和工作流引用…', task)

    def show_references(self):
        selection = self.selection()
        if len(selection) == 1 and self.mode == 'models':
            row = selection[0]
            references = row['workflows'] or '指定範圍內沒有找到引用這個檔名的工作流。'
            self.text_dialog(row['name'], references, self.root)

    @staticmethod
    def text_dialog(title, contents, parent):
        dialog = tk.Toplevel(parent)
        dialog.title(title)
        width, height = fit_window(dialog, 720, 375)
        dialog.geometry(f'{width}x{height}')
        dialog.transient(parent)
        panel = ttk.Frame(dialog, padding=12)
        panel.pack(fill='both', expand=True)
        text = tk.Text(panel, bg=PANEL, fg=INK, wrap='word', font=(FONT, BODY))
        vertical = ttk.Scrollbar(panel, orient='vertical', command=text.yview)
        text.configure(yscrollcommand=vertical.set)
        vertical.pack(side='right', fill='y')
        text.pack(side='left', fill='both', expand=True)
        text.insert('1.0', contents)
        text.configure(state='disabled')
        previous_grab = parent.grab_current()

        def close():
            dialog.destroy()
            if previous_grab is not None:
                previous_grab.grab_set()

        if previous_grab is not None:
            dialog.grab_set()
        dialog.bind('<Escape>', lambda _: close())
        dialog.protocol('WM_DELETE_WINDOW', close)
        button(panel, '關閉', close).pack(anchor='e', pady=(6, 0))

    def preview(self):
        rows = self.selection()
        if self.job or not rows or any(row['advice'] not in engine.RECYCLABLE for row in rows):
            return
        dialog = tk.Toplevel(self.root)
        dialog.title('確認移至資源回收筒')
        dialog.transient(self.root)
        width, height = fit_window(dialog, 770, 420)
        dialog.geometry(f'{width}x{height}')
        dialog.minsize(*fit_window(dialog, 600, 300))
        panel = ttk.Frame(dialog, padding=16)
        panel.pack(fill='both', expand=True)
        ttk.Label(panel, font=(FONT, 13, 'bold'), text=f"{len(rows):,} 筆檔案 · {pretty(sum(row['size'] for row in rows))}").pack(anchor='w')
        ttk.Label(panel, text='請確認檔案用途並關閉相關程式。若 Windows 詢問是否永久刪除，請按取消。', wraplength=width - px(dialog, 48)).pack(anchor='w', pady=(5, 10))
        listing = ttk.Frame(panel)
        listing.pack(fill='both', expand=True)
        text = tk.Text(listing, wrap='word', font=(FONT, BODY), bg=PANEL, fg=INK, padx=8, pady=8)
        scrollbar = ttk.Scrollbar(listing, orient='vertical', command=text.yview)
        text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        text.pack(fill='both', expand=True)
        for row in rows:
            text.insert('end', f"{row['path']}\n{pretty(row['size'])} · {row['reason']}\n\n")
        text.configure(state='disabled')
        footer = ttk.Frame(panel)
        footer.pack(fill='x', pady=(10, 0))

        def proceed():
            dialog.destroy()
            self.cleanup(rows)

        button(footer, '確認移動', proceed, True).pack(side='right')
        cancel = button(footer, '取消', dialog.destroy)
        cancel.pack(side='right', padx=8)
        cancel.focus_set()
        dialog.bind('<Escape>', lambda _: dialog.destroy())
        dialog.grab_set()

    def cleanup(self, rows):
        if self.job or self.db is None:
            return
        selected_ids = {row['id'] for row in rows}
        hwnd = int(self.root.wm_frame(), 0)
        disk_path = self.database

        def task():
            connection = engine.connect(disk_path)
            policy = engine.Policy()
            survivors = {}
            removed = []
            errors = []
            try:
                for index, row in enumerate(rows):
                    if self.cancel.is_set():
                        errors.extend(f"{entry['path']} · 已停止" for entry in rows[index:])
                        break
                    path = row['path']
                    self.report(index + 1, len(rows), 0, path)
                    try:
                        meta = engine.checked_file(row)
                        if meta.st_nlink != 1 or policy.classify(path, meta)[1] not in engine.RECYCLABLE:
                            raise OSError('目前位置、屬性或硬連結數量不允許由 App 移動')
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
                                raise OSError('請保留至少一份仍可核對內容的副本')
                            engine.checked_file(survivors[digest])
                        latest = engine.checked_file(row)
                        if latest.st_nlink != 1 or (latest.st_dev, latest.st_ino) != (meta.st_dev, meta.st_ino):
                            raise OSError('檔案在確認期間已替換')
                        if self.cancel.is_set():
                            raise engine.Cancelled
                        windows.recycle(path, hwnd)
                        removed.append(row)
                    except OSError as error:
                        errors.append(f'{path}\n{error}')
                    except engine.Cancelled:
                        errors.extend(f"{entry['path']} · 已停止" for entry in rows[index:])
                        break
                if removed:
                    with connection:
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
                return len(removed), sum(row['size'] for row in removed), errors
            finally:
                connection.close()

        self.launch('cleanup', '正在重新確認選取的檔案…', task)


def remove_database(path):
    for suffix in ('', '-wal', '-shm', '-journal'):
        Path(str(path) + suffix).unlink(missing_ok=True)


def clean_index_directory(directory):
    """Remove scan databases left by interrupted scans; keep the one the last scan points to."""
    keep = None
    try:
        keep = json.loads((directory / 'last-scan.json').read_text(encoding='utf-8')).get('database')
    except (OSError, ValueError, AttributeError):
        pass
    for path in directory.glob('scan-*.sqlite'):
        if path.name != keep:
            try:
                remove_database(path)
            except OSError:
                pass


def main():
    if sys.platform != 'win32':
        raise SystemExit('本程式需要 Windows 10 或 11。')
    windows.enable_dpi_awareness()
    root = tk.Tk()
    root.tk.call('tk', 'scaling', windows.system_dpi() / 72)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    clean_index_directory(DATA_DIR)
    launch_with_splash(root, DATA_DIR)
    root.mainloop()


if __name__ == '__main__':
    main()
