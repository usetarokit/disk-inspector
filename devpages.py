"""Quick-clean checklist and code-project artifact pages.

Both pages work without the full disk scan. They run their own worker threads and
talk to Tk only through a queue polled on the UI thread.
"""

import json
import os
import queue
import threading
import time
import tkinter as tk
from dataclasses import asdict
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import cleaners
import projects

FONT = 'Microsoft JhengHei UI'
BODY, TITLE = 9, 14  # points: 9 pt is 12 px at 100% scaling
BG, PANEL, LINE, INK, MUTED = '#f7f5f9', '#ffffff', '#ded8e5', '#30263b', '#685e72'
ON, OFF = '☑', '☐'
LEVELS = {
    'safe': ('#166534', '#ecf9f0', '● 安全'),
    'cost': ('#92560a', '#fff6e6', '● 有重建成本'),
    'info': ('#5b6474', '#f2f4f7', '○ 僅供查看'),
}
DATA = Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'TaroKit' / 'DiskInspector'
SETTINGS = DATA / 'settings.json'


def pretty(size):
    amount = float(size)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if amount < 1024 or unit == 'TB':
            return f'{amount:,.0f} {unit}' if unit == 'B' else f'{amount:,.1f} {unit}'
        amount /= 1024


def load_settings():
    try:
        return json.loads(SETTINGS.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def save_settings(**values):
    data = load_settings()
    data.update(values)
    try:
        SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    except OSError:
        pass


def save_cache(name, data):
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        pending = DATA / f'{name}.json.tmp'
        pending.write_text(json.dumps({'time': time.time(), 'data': data}, ensure_ascii=False), encoding='utf-8')
        os.replace(pending, DATA / f'{name}.json')
    except OSError:
        pass


def load_cache(name):
    try:
        cached = json.loads((DATA / f'{name}.json').read_text(encoding='utf-8'))
        return cached['time'], cached['data']
    except (OSError, ValueError, KeyError, TypeError):
        return None, None


def stamp(value):
    return time.strftime('%Y-%m-%d %H:%M', time.localtime(value))


def chip(parent, color, background, text):
    tk.Label(parent, text=f' {text} ', fg=color, bg=background, font=(FONT, 8, 'bold'),
             highlightbackground=LINE, highlightthickness=1).pack(side='left', padx=(0, 6))


def confirm(root, px, title, heading, lines, warning, action_text):
    """Modal list dialog. Returns True when the user presses the action button."""
    dialog = tk.Toplevel(root)
    dialog.title(title)
    dialog.transient(root)
    dialog.geometry(f'{px(760)}x{px(470)}')
    panel = ttk.Frame(dialog, padding=px(16))
    panel.pack(fill='both', expand=True)
    ttk.Label(panel, text=heading, font=(FONT, 12, 'bold')).pack(anchor='w')
    ttk.Label(panel, text=warning, wraplength=px(720), foreground='#8a2b0c').pack(anchor='w', pady=(4, 10))
    box = ttk.Frame(panel)
    box.pack(fill='both', expand=True)
    text = tk.Text(box, wrap='none', font=(FONT, BODY), bg=PANEL, fg=INK, padx=8, pady=8)
    bar = ttk.Scrollbar(box, orient='vertical', command=text.yview)
    text.configure(yscrollcommand=bar.set)
    bar.pack(side='right', fill='y')
    text.pack(fill='both', expand=True)
    text.insert('1.0', '\n'.join(lines))
    text.configure(state='disabled')
    answer = {'ok': False}
    footer = ttk.Frame(panel)
    footer.pack(fill='x', pady=(10, 0))

    def accept():
        answer['ok'] = True
        dialog.destroy()

    ttk.Button(footer, text=action_text, style='Primary.TButton', command=accept).pack(side='right')
    cancel = ttk.Button(footer, text='取消', command=dialog.destroy)
    cancel.pack(side='right', padx=8)
    cancel.focus_set()
    dialog.bind('<Escape>', lambda _: dialog.destroy())
    dialog.grab_set()
    root.wait_window(dialog)
    return answer['ok']


class Page:
    """Shared plumbing: a frame, a worker thread and a UI-thread event queue."""

    def __init__(self, parent, app, title, subtitle):
        self.app = app
        self.root = app.root
        self.px = lambda size: app_px(self.root, size)
        self.frame = tk.Frame(parent, bg=BG)
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.worker = None
        head = tk.Frame(self.frame, bg=BG)
        head.pack(fill='x')
        tk.Label(head, text=title, bg=BG, fg=INK, font=(FONT, TITLE, 'bold'), anchor='w').pack(side='left')
        self.actions = tk.Frame(head, bg=BG)
        self.actions.pack(side='right')
        self.subtitle = ttk.Label(self.frame, text=subtitle, foreground=MUTED, wraplength=self.px(860))
        self.subtitle.pack(fill='x', pady=(2, 8))
        self.frame.bind('<Configure>', lambda event: self.subtitle.configure(wraplength=max(200, event.width - 8)))
        self.status = tk.StringVar()
        self.root.after(100, self.poll)

    @property
    def busy(self):
        return self.worker is not None and self.worker.is_alive()

    def run(self, task):
        if self.busy:
            return False
        self.cancel.clear()

        def body():
            try:
                task()
            except Exception as error:  # Report instead of losing the thread silently.
                self.events.put(('error', str(error)))
            finally:
                self.events.put(('idle', None))

        self.worker = threading.Thread(target=body, daemon=True)
        self.worker.start()
        self.started()
        return True

    def poll(self):
        try:
            for _ in range(400):
                event, value = self.events.get_nowait()
                if event == 'error':
                    messagebox.showerror('作業中止', value, parent=self.root)
                elif event == 'idle':
                    self.finished()
                else:
                    self.handle(event, value)
        except queue.Empty:
            pass
        if self.frame.winfo_exists():
            self.root.after(80, self.poll)

    def footer(self):
        bottom = ttk.Frame(self.frame)
        bottom.pack(side='bottom', fill='x')
        self.progress = ttk.Progressbar(bottom, mode='indeterminate')
        self.progress.pack(fill='x', pady=(6, 4))
        ttk.Label(bottom, textvariable=self.status, foreground=MUTED, wraplength=self.px(900)).pack(fill='x')
        return bottom

    def started(self):
        self.progress.start(14)

    def finished(self):
        self.progress.stop()

    def handle(self, event, value):
        pass


def app_px(widget, units):
    return round(units * float(widget.tk.call('tk', 'scaling')) * 72 / 96)


class QuickClean(Page):
    def __init__(self, parent, app):
        super().__init__(parent, app, '一鍵清理',
                         '不需要完整掃描。系統、瀏覽器、套件管理器、IDE 和 AI 工具的快取都列在這裡。'
                         '綠色可以放心清；橘色清了之後要重新下載或重建，預設不勾；灰色只說明位置和處理方式。')
        self.admin = cleaners.is_admin()
        self.measures = {}
        self.checked = set()
        self.touched = set()
        self.items = {}
        self.groups = {}
        if not self.admin:
            ttk.Button(self.actions, text='以系統管理員重新啟動', command=self.elevate).pack(side='right', padx=(6, 0))
        self.measure_button = ttk.Button(self.actions, text='重新計算', command=self.measure)
        self.measure_button.pack(side='right')
        legend = tk.Frame(self.frame, bg=BG)
        legend.pack(fill='x', pady=(0, 6))
        for color, background, text in LEVELS.values():
            chip(legend, color, background, text)
        chip(legend, '#9aa3b2', PANEL, '淡色：目前無法清理（看下方原因）')

        bottom = self.footer()
        row = ttk.Frame(bottom)
        row.pack(fill='x', before=self.progress, pady=(6, 0))
        self.summary = tk.Label(row, bg=BG, fg=INK, font=(FONT, 10, 'bold'), anchor='w')
        self.summary.pack(side='left')
        self.clean_button = ttk.Button(row, text='清理已勾選…', style='Primary.TButton', command=self.clean)
        self.clean_button.pack(side='right')
        ttk.Button(row, text='全部取消', command=lambda: self.select_all(False)).pack(side='right', padx=6)
        ttk.Button(row, text='勾選所有綠色項目', command=lambda: self.select_all(True)).pack(side='right')
        ttk.Button(row, text='在總管開啟', command=self.reveal).pack(side='right', padx=6)
        self.detail = ttk.Label(bottom, foreground=INK, wraplength=self.px(900), justify='left')
        self.detail.pack(fill='x', before=row, pady=(6, 0))

        box = ttk.Frame(self.frame)
        box.pack(fill='both', expand=True)
        self.tree = ttk.Treeview(box, columns=('size', 'level', 'method'), selectmode='browse')
        bar = ttk.Scrollbar(box, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=bar.set)
        self.tree.grid(row=0, column=0, sticky='nsew')
        bar.grid(row=0, column=1, sticky='ns')
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        for key, label, width, anchor in (('#0', '項目', 360, 'w'), ('size', '可釋放', 175, 'e'),
                                          ('level', '安全程度', 190, 'w'), ('method', '清理方式', 360, 'w')):
            self.tree.heading(key, text=label, anchor=anchor)
            self.tree.column(key, width=self.px(width), anchor=anchor, stretch=key == 'method')
        for level, (color, background, _) in LEVELS.items():
            self.tree.tag_configure(level, foreground=color, background=background)
        self.tree.tag_configure('blocked', foreground='#9aa3b2', background=PANEL)
        self.tree.tag_configure('group', font=(FONT, BODY, 'bold'), background='#eee9f2', foreground=INK)
        self.tree.bind('<Button-1>', self.click)
        self.tree.bind('<space>', lambda _: self.toggle(self.tree.focus()))
        self.tree.bind('<<TreeviewSelect>>', lambda _: self.describe())
        for group in cleaners.GROUPS:
            self.groups[group] = self.tree.insert('', 'end', text=group, open=True, tags=('group',))
        for target in cleaners.CATALOG:
            iid = self.tree.insert(self.groups[target.group], 'end', text=f'{OFF}  {target.name}',
                                   values=('計算中…', LEVELS[target.safety][2], target.method()), tags=('blocked',))
            self.items[iid] = target
        self.update_summary()
        when, data = load_cache('quick')
        if data:
            for key, values in data.get('measures', {}).items():
                if key in cleaners.BY_KEY:
                    try:
                        self.measures[key] = cleaners.Measure(**values)
                    except TypeError:
                        continue
            self.checked = {key for key in data.get('checked', []) if key in self.measures}
            self.touched = set(data.get('touched', []))
            for target in cleaners.CATALOG:
                if target.key in self.measures:
                    if self.reason(target):
                        self.checked.discard(target.key)
                    self.render(target.key)
            self.update_summary()
            self.status.set(f'顯示 {stamp(when)} 的計算結果。按「重新計算」取得最新大小。')
            missing = {target.key for target in cleaners.CATALOG if target.key not in self.measures}
            if missing:  # Items added in a newer version than the cached results.
                self.measure(missing)
        else:
            self.measure()

    def elevate(self):
        if self.app.job or self.busy:
            messagebox.showinfo('作業進行中', '請等目前作業完成再重新啟動。', parent=self.root)
            return
        if cleaners.relaunch_as_admin(Path(__file__).with_name('app.py')):
            self.app.close()

    def measure(self, keys=None):
        targets = [target for target in cleaners.CATALOG if keys is None or target.key in keys]
        excluded = (str(self.app.index_directory),)

        def task():
            running = cleaners.running_processes()
            for index, target in enumerate(targets):
                if self.cancel.is_set():
                    return
                self.events.put(('status', f'正在計算 {index + 1}/{len(targets)} · {target.name}'))
                self.events.put(('measured', (target.key, cleaners.measure(target, self.cancel, running, excluded))))
            self.events.put(('status', '計算完成。點選項目可看說明，點勾選框切換。'))

        if self.run(task):
            self.measure_button.state(['disabled'])
            self.clean_button.state(['disabled'])

    def handle(self, event, value):
        if event == 'status':
            self.status.set(value)
        elif event == 'measured':
            key, measured = value
            self.measures[key] = measured
            target = cleaners.BY_KEY[key]
            reason = self.reason(target)
            if key not in self.touched:
                if reason is None and target.safety == cleaners.SAFE and not measured.running:
                    self.checked.add(key)
                else:
                    self.checked.discard(key)
            if reason is not None:
                self.checked.discard(key)
            self.render(key)
            self.update_summary()
        elif event == 'cleaned':
            self.status.set(value)

    def finished(self):
        super().finished()
        self.measure_button.state(['!disabled'])
        self.clean_button.state(['!disabled'])
        self.update_summary()
        save_cache('quick', {'measures': {key: asdict(value) for key, value in self.measures.items()},
                             'checked': sorted(self.checked), 'touched': sorted(self.touched)})

    def reason(self, target):
        return cleaners.can_clean(target, self.measures.get(target.key), self.admin)

    def iid(self, key):
        return next(iid for iid, target in self.items.items() if target.key == key)

    def render(self, key):
        target = cleaners.BY_KEY[key]
        measured = self.measures.get(key)
        reason = self.reason(target)
        mark = '' if target.safety == cleaners.INFO else (ON if key in self.checked else OFF) + '  '
        level = LEVELS[target.safety][2]
        if measured and measured.running:
            level += ' · 程式執行中'
        if target.admin and not self.admin:
            level += ' · 需管理員'
        if measured is None:
            size = '計算中…'
        elif target.safety == cleaners.INFO or measured.eligible == measured.size:
            size = pretty(measured.size) if measured.roots else '—'
        else:
            size = f'{pretty(measured.eligible)} / {pretty(measured.size)}'
        tag = target.safety if reason is None or target.safety == cleaners.INFO and measured and measured.size else 'blocked'
        self.tree.item(self.iid(key), text=f'{mark}{target.name}', values=(size, level, target.method()), tags=(tag,))

    def update_summary(self):
        totals = {}
        for target in cleaners.CATALOG:
            measured = self.measures.get(target.key)
            if measured and target.safety != cleaners.INFO:
                totals[target.group] = totals.get(target.group, 0) + measured.eligible
        for group, iid in self.groups.items():
            self.tree.item(iid, text=f'{group}', values=(pretty(totals.get(group, 0)), '', ''))
        selected = sum(self.measures[key].eligible for key in self.checked if key in self.measures)
        self.summary.configure(text=f'已勾選 {len(self.checked)} 項 · 預計釋放約 {pretty(selected)}')
        self.clean_button.state(['!disabled'] if self.checked and not self.busy else ['disabled'])

    def click(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid or self.tree.identify_element(event.x, event.y) == 'Treeitem.indicator':
            return
        if self.tree.identify_column(event.x) == '#0':
            self.toggle(iid)

    def toggle(self, iid):
        if not iid or self.busy:
            return
        if iid in self.groups.values():
            children = [self.items[child].key for child in self.tree.get_children(iid)
                        if self.reason(self.items[child]) is None]
            state = not all(key in self.checked for key in children)
            for key in children:
                self.set_checked(key, state)
        else:
            target = self.items[iid]
            reason = self.reason(target)
            if reason:
                self.status.set(f'{target.name}：{reason}')
                return
            self.set_checked(target.key, target.key not in self.checked)
        self.update_summary()

    def set_checked(self, key, state):
        self.touched.add(key)
        (self.checked.add if state else self.checked.discard)(key)
        self.render(key)

    def select_all(self, state):
        if self.busy:
            return
        for target in cleaners.CATALOG:
            if not state:
                self.set_checked(target.key, False)
            elif target.safety == cleaners.SAFE and self.reason(target) is None:
                self.set_checked(target.key, True)
        self.update_summary()

    def describe(self):
        iid = self.tree.focus()
        target = self.items.get(iid)
        if target is None:
            self.detail.configure(text='')
            return
        measured = self.measures.get(target.key)
        lines = [target.note]
        reason = self.reason(target)
        if reason and target.safety != cleaners.INFO:
            lines.append(f'目前無法清理：{reason}')
        if measured and measured.running:
            lines.append(f'執行中：{", ".join(measured.running)}。建議先關閉，否則使用中的檔案會被略過。')
        if measured and measured.roots:
            shown = measured.roots[:3]
            more = f'（另有 {len(measured.roots) - 3} 個位置）' if len(measured.roots) > 3 else ''
            lines.append('位置：' + '；'.join(shown) + more)
        self.detail.configure(text='\n'.join(lines))

    def reveal(self):
        target = self.items.get(self.tree.focus())
        measured = self.measures.get(target.key) if target else None
        if not measured or not measured.roots:
            return
        location = measured.roots[0]
        try:
            if location.startswith('shell:') or os.path.isdir(location):
                os.startfile(location)
            else:
                import subprocess
                subprocess.Popen(['explorer.exe', f'/select,{location}'])
        except OSError as error:
            messagebox.showerror('無法開啟', str(error), parent=self.root)

    def clean(self):
        keys = [target.key for target in cleaners.CATALOG if target.key in self.checked]
        if not keys or self.busy or self.app.job:
            return
        lines = []
        total = 0
        for key in keys:
            target, measured = cleaners.BY_KEY[key], self.measures[key]
            total += measured.eligible
            lines.append(f'{pretty(measured.eligible):>12}   {target.name}   ·  {target.method()}')
        warning = ('快取會直接刪除，不經過資源回收筒；需要時程式會自動重建或重新下載。'
                   '使用中的檔案會自動略過。橘色項目清理後，第一次使用相關工具會比較慢。')
        if not confirm(self.root, self.px, '確認清理', f'清理 {len(keys)} 項 · 約 {pretty(total)}',
                       lines, warning, '開始清理'):
            return
        hwnd = int(self.root.wm_frame(), 0)
        excluded = (str(self.app.index_directory),)
        report = []

        def task():
            freed_total = 0
            for index, key in enumerate(keys):
                if self.cancel.is_set():
                    break
                target = cleaners.BY_KEY[key]
                self.events.put(('cleaned', f'正在清理 {index + 1}/{len(keys)} · {target.name}'))

                def progress(path, freed, name=target.name):
                    self.events.put(('cleaned', f'{name} · 已釋放 {pretty(freed)} · {path}'))

                freed, _, errors = cleaners.clean(target, self.cancel, progress, excluded, hwnd)
                freed_total += freed
                report.append((target.name, freed, errors))
            self.events.put(('report', (freed_total, report)))

        self.run(task)
        self.clean_button.state(['disabled'])
        self.measure_button.state(['disabled'])
        self.pending_keys = keys

    def poll(self):
        # Intercept the cleaning report so the dialog opens on the UI thread after the worker ends.
        try:
            while True:
                event, value = self.events.get_nowait()
                if event == 'report':
                    self.pending_report = value
                elif event == 'error':
                    messagebox.showerror('作業中止', value, parent=self.root)
                elif event == 'idle':
                    self.finished()
                    if getattr(self, 'pending_report', None):
                        report, self.pending_report = self.pending_report, None
                        self.show_report(*report)
                        self.measure(set(self.pending_keys))
                else:
                    self.handle(event, value)
        except queue.Empty:
            pass
        if self.frame.winfo_exists():
            self.root.after(80, self.poll)

    def show_report(self, freed, report):
        skipped = sum(len(errors) for _, _, errors in report)
        self.status.set(f'清理完成 · 釋放 {pretty(freed)} · 略過 {skipped:,} 個使用中或無法刪除的項目')
        lines = [f'{pretty(amount):>12}   {name}' + (f'   （略過 {len(errors):,}）' if errors else '')
                 for name, amount, errors in report]
        details = [error for _, _, errors in report for error in errors[:5]]
        if details:
            lines += ['', '略過的項目範例：', *details[:20]]
        dialog = tk.Toplevel(self.root)
        dialog.title('清理結果')
        dialog.transient(self.root)
        panel = ttk.Frame(dialog, padding=self.px(16))
        panel.pack(fill='both', expand=True)
        ttk.Label(panel, text=f'已釋放 {pretty(freed)}', font=(FONT, 13, 'bold')).pack(anchor='w')
        text = tk.Text(panel, width=90, height=16, font=(FONT, BODY), bg=PANEL, fg=INK, wrap='none')
        text.pack(fill='both', expand=True, pady=8)
        text.insert('1.0', '\n'.join(lines))
        text.configure(state='disabled')
        ttk.Button(panel, text='關閉', command=dialog.destroy).pack(anchor='e')
        dialog.bind('<Escape>', lambda _: dialog.destroy())


class ProjectArtifacts(Page):
    COLUMNS = (('#0', '專案', 250, 'w'), ('label', '產物', 150, 'w'), ('size', '大小', 100, 'e'),
               ('idle', '專案最後變動', 110, 'e'), ('rebuild', '重建方式', 170, 'w'), ('path', '位置', 380, 'w'))

    def __init__(self, parent, app):
        super().__init__(parent, app, '開發專案產物',
                         '像 npkill／kondo 一樣，在程式碼資料夾裡找 node_modules、.venv、target、bin/obj、build 等可重建的資料夾。'
                         '只有旁邊有 package.json、Cargo.toml、*.csproj 等專案檔時才列出，避免誤判。')
        settings = load_settings()
        saved = [path for path in settings.get('project_roots', []) if os.path.isdir(path)]
        self.roots = saved or projects.auto_roots([path for path, fixed in app.drive_list if fixed])
        self.root_path = tk.StringVar()
        self.show_roots()
        self.days = tk.StringVar(value=str(settings.get('stale_days', 30)))
        self.found = {}
        self.checked = set()
        self.sort = ('size', True)
        self.stop_button = ttk.Button(self.actions, text='停止', command=self.cancel.set)
        self.stop_button.pack(side='right')
        self.stop_button.state(['disabled'])
        self.find_button = ttk.Button(self.actions, text='開始尋找', style='Primary.TButton', command=self.start)
        self.find_button.pack(side='right', padx=6)
        ttk.Button(self.actions, text='自動範圍', command=self.auto_scope).pack(side='right')
        ttk.Button(self.actions, text='只找一個資料夾…', command=lambda: self.choose(replace=True)).pack(side='right', padx=6)
        ttk.Button(self.actions, text='加入資料夾…', command=self.choose).pack(side='right')

        scope = tk.Frame(self.frame, bg=BG)
        scope.pack(fill='x', pady=(0, 4))
        ttk.Label(scope, text='範圍').pack(side='left', anchor='n')
        self.scope_label = ttk.Label(scope, textvariable=self.root_path, foreground=INK, font=(FONT, BODY, 'bold'),
                                     wraplength=self.px(900), justify='left')
        self.scope_label.pack(side='left', padx=(6, 0), fill='x', expand=True)
        options = tk.Frame(self.frame, bg=BG)
        options.pack(fill='x', pady=(0, 6))
        ttk.Label(options, text='超過').pack(side='left')
        entry = ttk.Entry(options, textvariable=self.days, width=5)
        entry.pack(side='left', padx=4)
        entry.bind('<Return>', lambda _: self.check_stale())
        ttk.Label(options, text='天沒動的專案算「久未使用」').pack(side='left')
        ttk.Button(options, text='只勾選久未使用的', command=self.check_stale).pack(side='left', padx=8)
        legend = tk.Frame(options, bg=BG)
        legend.pack(side='right')
        chip(legend, *LEVELS['safe'][:2], '● 久未使用，建議清')
        chip(legend, *LEVELS['cost'][:2], '● 近期在用，清了要重裝或重建')

        bottom = self.footer()
        row = ttk.Frame(bottom)
        row.pack(fill='x', before=self.progress, pady=(6, 0))
        self.summary = tk.Label(row, bg=BG, fg=INK, font=(FONT, 10, 'bold'), anchor='w')
        self.summary.pack(side='left')
        self.delete_button = ttk.Button(row, text='永久刪除已勾選…', style='Primary.TButton', command=self.delete)
        self.delete_button.pack(side='right')
        ttk.Button(row, text='全部取消', command=lambda: self.set_all(False)).pack(side='right', padx=6)
        ttk.Button(row, text='全選', command=lambda: self.set_all(True)).pack(side='right')
        ttk.Button(row, text='在總管開啟', command=self.reveal).pack(side='right', padx=6)

        box = ttk.Frame(self.frame)
        box.pack(fill='both', expand=True)
        self.tree = ttk.Treeview(box, columns=[key for key, *_ in self.COLUMNS[1:]], selectmode='browse')
        bar = ttk.Scrollbar(box, orient='vertical', command=self.tree.yview)
        xbar = ttk.Scrollbar(box, orient='horizontal', command=self.tree.xview)
        self.tree.configure(yscrollcommand=bar.set, xscrollcommand=xbar.set)
        self.tree.grid(row=0, column=0, sticky='nsew')
        bar.grid(row=0, column=1, sticky='ns')
        xbar.grid(row=1, column=0, sticky='ew')
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        for key, label, width, anchor in self.COLUMNS:
            self.tree.heading(key, text=label, anchor=anchor, command=lambda field=key: self.sort_by(field))
            self.tree.column(key, width=self.px(width), anchor=anchor, stretch=key == 'path')
        for level in ('safe', 'cost'):
            self.tree.tag_configure(level, foreground=LEVELS[level][0], background=LEVELS[level][1])
        self.tree.bind('<Button-1>', self.click)
        self.tree.bind('<space>', lambda _: self.toggle(self.tree.focus()))
        self.update_summary()
        self.status.set('選擇放程式碼的資料夾（例如 D:\\code 或 C:\\Users\\你\\source\\repos），再按「開始尋找」。')
        when, data = load_cache('projects')
        if data:
            for values in data.get('items', []):
                try:
                    item = projects.Artifact(**values)
                except TypeError:
                    continue
                iid = self.tree.insert('', 'end', text='', values=())
                self.found[iid] = item
            self.checked = {path for path in data.get('checked', []) if any(i.path == path for i in self.found.values())}
            for iid in self.found:
                self.render(iid)
            self.resort()
            self.update_summary()
            self.status.set(f'顯示 {stamp(when)} 找到的結果。按「開始尋找」重新整理。')

    def show_roots(self):
        self.root_path.set('；'.join(self.roots) if self.roots else '（尚未選擇，按「加入資料夾」或「自動範圍」）')

    def auto_scope(self):
        if self.busy:
            return
        self.roots = projects.auto_roots([path for path, fixed in self.app.drive_list if fixed])
        save_settings(project_roots=self.roots)
        self.show_roots()

    def remember(self):
        save_cache('projects', {'root': self.root_path.get(), 'checked': sorted(self.checked),
                                'items': [asdict(item) for item in self.found.values()]})

    def stale_days(self):
        try:
            return max(0, int(self.days.get()))
        except ValueError:
            return 30

    def choose(self, replace=False):
        if self.busy:
            return
        selected = filedialog.askdirectory(parent=self.root, initialdir=self.roots[0] if self.roots else str(Path.home()))
        if not selected:
            return
        selected = os.path.normpath(selected)
        self.roots = [selected] if replace else [*self.roots, selected]
        self.roots = projects.outermost(self.roots)
        save_settings(project_roots=self.roots)
        self.show_roots()

    def start(self):
        roots = [path for path in self.roots if os.path.isdir(path)]
        if not roots:
            messagebox.showinfo('沒有範圍', '請先加入程式碼資料夾，或按「自動範圍」。', parent=self.root)
            return
        save_settings(project_roots=self.roots, stale_days=self.stale_days())
        self.found.clear()
        self.checked.clear()
        self.tree.delete(*self.tree.get_children())
        excluded = (str(self.app.index_directory),)
        started = time.monotonic()
        last = [0.0]

        def progress(path):
            now = time.monotonic()
            if now - last[0] > 0.2:
                last[0] = now
                self.events.put(('status', f'尋找中 · {path}'))

        def task():
            for root in roots:
                if self.cancel.is_set():
                    break
                projects.find(root, self.cancel, lambda item: self.events.put(('found', item)), progress, excluded)
            label = '已停止' if self.cancel.is_set() else '尋找完成'
            self.events.put(('done', f'{label} · {time.monotonic() - started:.1f} 秒'))

        if self.run(task):
            self.find_button.state(['disabled'])
            self.stop_button.state(['!disabled'])
            self.delete_button.state(['disabled'])

    def finished(self):
        super().finished()
        self.find_button.state(['!disabled'])
        self.stop_button.state(['disabled'])
        self.update_summary()

    def handle(self, event, value):
        if event == 'status':
            self.status.set(value)
        elif event == 'found':
            stale = value.idle_days >= self.stale_days()
            if stale and value.size:
                self.checked.add(value.path)
            iid = self.tree.insert('', 'end', text='', values=())
            self.found[iid] = value
            self.render(iid)
            self.update_summary()
        elif event == 'done':
            self.resort()
            self.remember()
            count = len(self.found)
            self.status.set(f'{value} · 找到 {count:,} 個資料夾 · {pretty(sum(item.size for item in self.found.values()))}'
                            f'。已預先勾選超過 {self.stale_days()} 天沒動的專案。')
        elif event == 'deleted':
            iid, ok = value
            if ok and iid in self.found:
                self.checked.discard(self.found.pop(iid).path)
                self.tree.delete(iid)
            self.update_summary()
        elif event == 'report':
            freed, errors = value
            self.remember()
            self.status.set(f'刪除完成 · 釋放 {pretty(freed)} · 未能刪除 {len(errors):,} 項')
            if errors:
                messagebox.showinfo('部分項目未刪除', '\n\n'.join(errors[:10]), parent=self.root)

    def render(self, iid):
        item = self.found[iid]
        stale = item.idle_days >= self.stale_days()
        mark = ON if item.path in self.checked else OFF
        name = os.path.basename(item.project) or item.project
        idle = '今天' if item.idle_days == 0 else f'{item.idle_days:,} 天前'
        self.tree.item(iid, text=f'{mark}  {name}', tags=('safe' if stale else 'cost',),
                       values=(f'{item.stack} · {item.label}', pretty(item.size), idle,
                               item.rebuild, item.path))

    def resort(self):
        key, descending = self.sort
        fields = {'#0': lambda item: os.path.basename(item.project).lower(), 'label': lambda item: item.label,
                  'size': lambda item: item.size, 'idle': lambda item: item.idle_days,
                  'rebuild': lambda item: item.rebuild, 'path': lambda item: item.path.lower()}
        ordered = sorted(self.found, key=lambda iid: fields[key](self.found[iid]), reverse=descending)
        for index, iid in enumerate(ordered):
            self.tree.move(iid, '', index)

    def sort_by(self, key):
        self.sort = (key, not self.sort[1] if self.sort[0] == key else key in ('size', 'idle'))
        self.resort()

    def update_summary(self):
        chosen = [item for item in self.found.values() if item.path in self.checked]
        total = sum(item.size for item in self.found.values())
        self.summary.configure(text=f'已勾選 {len(chosen):,} 個 · {pretty(sum(item.size for item in chosen))}'
                                    f'　（共找到 {pretty(total)}）')
        self.delete_button.state(['!disabled'] if chosen and not self.busy else ['disabled'])

    def click(self, event):
        iid = self.tree.identify_row(event.y)
        if iid and self.tree.identify_column(event.x) == '#0':
            self.toggle(iid)

    def toggle(self, iid):
        if not iid or self.busy or iid not in self.found:
            return
        path = self.found[iid].path
        (self.checked.discard if path in self.checked else self.checked.add)(path)
        self.render(iid)
        self.update_summary()

    def set_all(self, state):
        if self.busy:
            return
        self.checked = {item.path for item in self.found.values()} if state else set()
        for iid in self.found:
            self.render(iid)
        self.update_summary()

    def check_stale(self):
        if self.busy:
            return
        save_settings(stale_days=self.stale_days())
        days = self.stale_days()
        self.checked = {item.path for item in self.found.values() if item.idle_days >= days and item.size}
        for iid in self.found:
            self.render(iid)
        self.update_summary()

    def reveal(self):
        item = self.found.get(self.tree.focus())
        if item:
            try:
                os.startfile(item.path)
            except OSError as error:
                messagebox.showerror('無法開啟', str(error), parent=self.root)

    def delete(self):
        chosen = [(iid, item) for iid, item in self.found.items() if item.path in self.checked]
        if not chosen or self.busy or self.app.job:
            return
        total = sum(item.size for _, item in chosen)
        heavy = sum(1 for _, item in chosen if item.heavy)
        lines = [f'{pretty(item.size):>12}   {item.label:<14}  {item.path}' for _, item in chosen]
        warning = ('這些資料夾會永久刪除，不經過資源回收筒（node_modules 這類幾萬個小檔案放進回收筒會非常慢）。'
                   '刪除前會再確認旁邊仍有專案檔。之後用表格中的「重建方式」就能還原。'
                   + (f'其中 {heavy} 個是依賴或虛擬環境，需要網路重新安裝。' if heavy else '')
                   + '在 OneDrive 等同步資料夾內刪除，雲端也會一起刪除。')
        if not confirm(self.root, self.px, '確認永久刪除', f'刪除 {len(chosen):,} 個資料夾 · {pretty(total)}',
                       lines, warning, '永久刪除'):
            return

        def task():
            errors = []
            freed = 0
            for index, (iid, item) in enumerate(chosen):
                if self.cancel.is_set():
                    break
                self.events.put(('status', f'正在刪除 {index + 1}/{len(chosen)} · {item.path}'))
                ok = projects.delete(item.path, errors)
                freed += item.size if ok else 0
                self.events.put(('deleted', (iid, ok)))
            self.events.put(('report', (freed, errors)))

        if self.run(task):
            self.delete_button.state(['disabled'])
            self.stop_button.state(['!disabled'])
