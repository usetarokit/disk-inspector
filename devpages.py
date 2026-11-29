"""Quick-clean checklist and code-project artifact pages.

Both pages work without the full disk scan. They run their own worker threads and
talk to Tk only through a queue polled on the UI thread.
"""

import json
import os
import queue
import shutil
import tempfile
import threading
import time
import tkinter as tk
from dataclasses import asdict
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import charts
import cleaners
import i18n
import projects
import windows
from i18n import t

def ui_font():
    return i18n.ui_font()


BODY, TITLE = 9, 14  # points: 9 pt is 12 px at 100% scaling
BG, PANEL, LINE, INK, MUTED = '#f7f5f9', '#ffffff', '#ded8e5', '#30263b', '#685e72'
ON, OFF = '☑', '☐'
LEVELS = {
    'safe': ('#166534', '#ecf9f0', 'level.safe'),
    'cost': ('#92560a', '#fff6e6', 'level.cost'),
    'info': ('#5b6474', '#f2f4f7', 'level.info'),
}
DATA = Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'TaroKit' / 'DiskInspector'
SETTINGS = DATA / 'settings.json'


def level_text(level):
    return t(LEVELS[level][2])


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


def save_cache(name, data, *, partial=False, when=None):
    """partial marks results from a run the user stopped, so summaries do not treat them as complete."""
    pending = None
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', dir=DATA, encoding='utf-8', delete=False) as stream:
            pending = Path(stream.name)
            record = {'time': when or time.time(), 'data': data}
            if partial:
                record['partial'] = True
            json.dump(record, stream, ensure_ascii=False)
        os.replace(pending, DATA / f'{name}.json')
    except OSError:
        return False
    finally:
        if pending is not None:
            try:
                pending.unlink(missing_ok=True)
            except OSError:
                pass
    return True


def cache_partial(name):
    try:
        return bool(json.loads((DATA / f'{name}.json').read_text(encoding='utf-8')).get('partial'))
    except (OSError, ValueError, AttributeError):
        return False


def load_cache(name):
    try:
        cached = json.loads((DATA / f'{name}.json').read_text(encoding='utf-8'))
        return cached['time'], cached['data']
    except (OSError, ValueError, KeyError, TypeError):
        return None, None


def stamp(value):
    return time.strftime('%Y-%m-%d %H:%M', time.localtime(value))


def chip(parent, color, background, text):
    tk.Label(parent, text=f' {text} ', fg=color, bg=background, font=(ui_font(), 8, 'bold'),
             highlightbackground=LINE, highlightthickness=1).pack(side='left', padx=(0, 6))


def confirm(root, px, title, heading, lines, warning, action_text):
    """Modal list dialog. Returns True when the user presses the action button."""
    dialog = tk.Toplevel(root)
    dialog.title(title)
    dialog.transient(root)
    dialog.geometry(f'{px(760)}x{px(470)}')
    dialog.minsize(px(520), px(300))
    panel = ttk.Frame(dialog, padding=px(16))
    panel.pack(fill='both', expand=True)
    ttk.Label(panel, text=heading, font=(ui_font(), 12, 'bold')).pack(anchor='w')
    ttk.Label(panel, text=warning, wraplength=px(720), foreground='#8a2b0c').pack(anchor='w', pady=(4, 10))
    answer = {'ok': False}
    footer = ttk.Frame(panel)
    footer.pack(side='bottom', fill='x', pady=(10, 0))

    def accept():
        answer['ok'] = True
        dialog.destroy()

    ttk.Button(footer, text=action_text, style='Primary.TButton', command=accept).pack(side='right')
    cancel = ttk.Button(footer, text=t('btn.cancel'), command=dialog.destroy)
    cancel.pack(side='right', padx=8)
    cancel.focus_set()
    box = ttk.Frame(panel)
    box.pack(fill='both', expand=True)
    text = tk.Text(box, height=1, wrap='none', font=(ui_font(), BODY), bg=PANEL, fg=INK, padx=8, pady=8)
    bar = ttk.Scrollbar(box, orient='vertical', command=text.yview)
    text.configure(yscrollcommand=bar.set)
    bar.pack(side='right', fill='y')
    horizontal = ttk.Scrollbar(box, orient='horizontal', command=text.xview)
    text.configure(xscrollcommand=horizontal.set)
    horizontal.pack(side='bottom', fill='x')
    text.pack(fill='both', expand=True)
    text.insert('1.0', '\n'.join(lines))
    text.configure(state='disabled')
    dialog.bind('<Escape>', lambda _: dialog.destroy())
    dialog.grab_set()
    root.wait_window(dialog)
    return answer['ok']


def clock(seconds):
    """1:05 or 1:02:05; the same in every language."""
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours}:{minutes:02}:{seconds:02}' if hours else f'{minutes}:{seconds:02}'


class CleanupReport:
    def __init__(self, kind, items):
        self.kind = kind
        self.items = [{'target': item, 'status': 'not_started', 'bytes': 0, 'errors': []} for item in items]
        self.before = {}
        self.space_delta = {}
        self.started = None
        self.elapsed = None

    @staticmethod
    def free_space(roots):
        available = {}
        for root in sorted(roots):
            try:
                available[root] = shutil.disk_usage(root).free
            except OSError:
                continue
        return available

    def begin_space(self, paths, *, all_drives=False):
        self.started = time.monotonic()
        roots = {windows.volume_root(path) for path in paths}
        roots.discard(None)
        if all_drives:
            roots.update(root for root, _ in windows.drives())
        self.before = self.free_space(roots)

    def finish_space(self):
        if self.started is not None:
            self.elapsed = time.monotonic() - self.started
        after = self.free_space(self.before)
        self.space_delta = {root: free - self.before[root] for root, free in after.items()}

    def space_summary(self):
        """Disk space each drive gained, and how long the whole cleanup took."""
        if not self.space_delta:
            text = t('cleanup.space_unavailable')
        else:
            parts = [f'{root} {"+" if amount >= 0 else "−"}{pretty(abs(amount))}'
                     for root, amount in self.space_delta.items()]
            text = t('cleanup.space_change', changes=' · '.join(parts))
        if self.elapsed is not None:
            text += ' ' + t('cleanup.took', elapsed=clock(self.elapsed))
        return text

    def start(self, index):
        self.items[index]['status'] = 'incomplete'

    def finish(self, index, amount, errors, *, cancelled=False):
        status = 'completed'
        if cancelled or (errors and amount):
            status = 'incomplete'
        elif errors:
            status = 'skipped'
        self.items[index].update(status=status, bytes=amount, errors=list(errors))

    def fail(self, error):
        for item in self.items:
            if item['status'] == 'incomplete':
                item['errors'].append(str(error))
                break

    def save(self):
        return save_cache('last-cleanup', {'kind': self.kind, 'items': self.items, 'space_delta': self.space_delta,
                                           'elapsed': None if self.elapsed is None else round(self.elapsed, 1)})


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
        self.cleanup_running = False
        head = tk.Frame(self.frame, bg=BG)
        head.pack(fill='x')
        tk.Label(head, text=title, bg=BG, fg=INK, font=(ui_font(), TITLE, 'bold'), anchor='w').pack(side='left')
        self.actions = tk.Frame(head, bg=BG)
        self.actions.pack(side='right')
        self.subtitle = ttk.Label(self.frame, text=subtitle, foreground=MUTED, wraplength=self.px(860))
        self.subtitle.pack(fill='x', pady=(2, 8))
        self.frame.bind('<Configure>', lambda event: self.subtitle.configure(wraplength=max(200, event.width - 8)))
        self.status = tk.StringVar()
        self.timer = tk.StringVar()  # "Deleting · 0:12" while a cleanup runs
        self.root.after(100, self.poll)

    @property
    def busy(self):
        return self.worker is not None and self.worker.is_alive()

    def cleanup_blocked(self):
        """True, after saying why, when other work must end before this page may delete anything."""
        if self.app.cleanup_active:
            message = t('cleanup.busy_cleanup')
        elif self.app.job == 'scan':
            message = t('cleanup.busy_scan')
        elif self.app.job or self.busy:
            message = t('cleanup.busy_other')
        else:
            return False
        messagebox.showinfo(t('quick.busy_title'), message, parent=self.root)
        return True

    def run(self, task, *, cleanup=None):
        if self.busy or self.app.closing or (cleanup is not None and self.app.cleanup_active):
            return False
        self.cancel.clear()
        self.cleanup_running = cleanup is not None

        def body():
            try:
                task()
            except Exception as error:  # Report instead of losing the thread silently.
                if cleanup is not None:
                    cleanup.fail(error)
                self.events.put(('error', str(error)))
            finally:
                if cleanup is not None and not cleanup.save():
                    self.events.put(('error', t('cleanup.report_save_error')))
                self.events.put(('idle', None))

        self.worker = threading.Thread(target=body, daemon=cleanup is None)
        self.worker.start()
        self.started()
        if cleanup is not None:
            self.tick_cleanup(time.monotonic())
        return True

    def tick_cleanup(self, started):
        if self.busy and self.cleanup_running and self.frame.winfo_exists():
            self.timer.set(t('cleanup.elapsed_live', elapsed=clock(time.monotonic() - started)))
            self.root.after(1000, lambda: self.tick_cleanup(started))
        else:
            self.timer.set('')  # the report says how long it took

    def poll(self):
        try:
            for _ in range(400):
                event, value = self.events.get_nowait()
                if self.app.closing:
                    continue
                if event == 'error':
                    messagebox.showerror(t('dialog.aborted'), value, parent=self.root)
                elif event == 'idle':
                    self.finished()
                    self.app.page_finished()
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
        line = ttk.Frame(bottom)
        line.pack(fill='x')
        ttk.Label(line, textvariable=self.timer, foreground=INK).pack(side='right', anchor='n', padx=(12, 0))
        ttk.Label(line, textvariable=self.status, foreground=MUTED, wraplength=self.px(860)).pack(
            side='left', fill='x', expand=True)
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
        super().__init__(parent, app, t('quick.title'), t('quick.subtitle'))
        self.admin = cleaners.is_admin()
        self.measures = {}
        self.checked = set()
        self.touched = set()
        self.items = {}
        self.groups = {}
        if not self.admin:
            ttk.Button(self.actions, text=t('quick.btn_admin'), command=self.elevate).pack(side='right', padx=(6, 0))
        self.measure_button = ttk.Button(self.actions, text=t('quick.btn_recalc'), command=self.measure)
        self.measure_button.pack(side='right')
        legend = tk.Frame(self.frame, bg=BG)
        legend.pack(fill='x', pady=(0, 6))
        for color, background, text_key in LEVELS.values():
            chip(legend, color, background, t(text_key))
        chip(legend, '#9aa3b2', PANEL, t('level.blocked_legend'))

        self.chart = charts.ChartCanvas(self.frame, height=76)
        self.chart.pack(fill='x', pady=(0, 6))

        bottom = self.footer()
        row = ttk.Frame(bottom)
        row.pack(fill='x', before=self.progress, pady=(6, 0))
        self.summary = tk.Label(row, bg=BG, fg=INK, font=(ui_font(), 10, 'bold'), anchor='w')
        self.summary.pack(side='left')
        self.clean_button = ttk.Button(row, text=t('quick.btn_clean'), style='Primary.TButton', command=self.clean)
        self.clean_button.pack(side='right')
        ttk.Button(row, text=t('btn.clear_all'), command=lambda: self.select_all(False)).pack(side='right', padx=6)
        ttk.Button(row, text=t('quick.btn_select_green'), command=lambda: self.select_all(True)).pack(side='right')
        ttk.Button(row, text=t('btn.open_explorer'), command=self.reveal).pack(side='right', padx=6)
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
        for key, label, width, anchor in (('#0', t('quick.col_item'), 360, 'w'), ('size', t('quick.col_reclaim'), 175, 'e'),
                                          ('level', t('quick.col_safety'), 190, 'w'), ('method', t('quick.col_method'), 360, 'w')):
            self.tree.heading(key, text=label, anchor=anchor)
            self.tree.column(key, width=self.px(width), anchor=anchor, stretch=key == 'method')
        for level, (color, background, _) in LEVELS.items():
            self.tree.tag_configure(level, foreground=color, background=background)
        self.tree.tag_configure('blocked', foreground='#9aa3b2', background=PANEL)
        self.tree.tag_configure('group', font=(ui_font(), BODY, 'bold'), background='#eee9f2', foreground=INK)
        self.tree.bind('<Button-1>', self.click)
        self.tree.bind('<space>', lambda _: self.toggle(self.tree.focus()))
        self.tree.bind('<<TreeviewSelect>>', lambda _: self.describe())
        for group in cleaners.GROUPS:
            self.groups[group] = self.tree.insert('', 'end', text=cleaners.group_label(group), open=True, tags=('group',))
        for target in cleaners.CATALOG:
            iid = self.tree.insert(self.groups[target.group], 'end', text=f'{OFF}  {target.name}',
                                   values=(t('label.calculating'), level_text(target.safety), target.method()), tags=('blocked',))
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
            self.status.set(t('quick.cached_status', when=stamp(when)))
            missing = {target.key for target in cleaners.CATALOG if target.key not in self.measures}
            if missing:  # Items added in a newer version than the cached results.
                self.measure(missing)
        else:
            self.measure()

    def elevate(self):
        self.app.relaunch_as_admin()

    def measure(self, keys=None):
        targets = [target for target in cleaners.CATALOG if keys is None or target.key in keys]
        excluded = (str(self.app.index_directory),)

        def task():
            running = cleaners.running_processes()
            done = [0]

            def on_target(target, measured):
                done[0] += 1
                self.events.put(('measured', (target.key, measured)))
                self.events.put(('status', t('quick.measuring', current=done[0], total=len(targets), name=target.name)))

            cleaners.measure_batch(targets, self.cancel, running, excluded, on_target=on_target)
            self.events.put(('status', t('quick.measure_done')))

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
                             'checked': sorted(self.checked), 'touched': sorted(self.touched)},
                   partial=self.cancel.is_set())

    def reason(self, target):
        return cleaners.can_clean(target, self.measures.get(target.key), self.admin)

    def iid(self, key):
        return next(iid for iid, target in self.items.items() if target.key == key)

    def render(self, key):
        target = cleaners.BY_KEY[key]
        measured = self.measures.get(key)
        reason = self.reason(target)
        mark = '' if target.safety == cleaners.INFO else (ON if key in self.checked else OFF) + '  '
        level = level_text(target.safety)
        if measured and measured.running:
            level += t('quick.tag_running')
        if target.admin and not self.admin:
            level += t('quick.tag_admin')
        if measured is None:
            size = t('label.calculating')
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
            self.tree.item(iid, text=cleaners.group_label(group), values=(pretty(totals.get(group, 0)), '', ''))
        selected = sum(self.measures[key].eligible for key in self.checked if key in self.measures)
        self.summary.configure(text=t('quick.summary', count=len(self.checked), size=pretty(selected)))
        self.clean_button.state(['!disabled'] if self.checked and not self.busy else ['disabled'])
        self.update_chart()

    def update_chart(self):
        safe_bytes = safe_count = 0
        cost_bytes = cost_count = 0
        for target in cleaners.CATALOG:
            measured = self.measures.get(target.key)
            if not measured or measured.eligible <= 0:
                continue
            if target.safety == cleaners.SAFE:
                safe_bytes += measured.eligible
                safe_count += 1
            elif target.safety == cleaners.COST:
                cost_bytes += measured.eligible
                cost_count += 1
        total_cleanable = safe_bytes + cost_bytes
        selected = sum(self.measures[key].eligible for key in self.checked if key in self.measures)
        segments = []
        if safe_bytes > 0 or total_cleanable == 0:
            segments.append({
                'key': 'safe',
                'label': t('chart.quick_safe', size=pretty(safe_bytes)),
                'value': safe_bytes,
                'color': charts.VERDICT_COLORS['green'],
                'tooltip': t('chart.quick_tip_safe', size=pretty(safe_bytes), count=safe_count),
            })
        if cost_bytes > 0 or total_cleanable == 0:
            segments.append({
                'key': 'cost',
                'label': t('chart.quick_cost', size=pretty(cost_bytes)),
                'value': cost_bytes,
                'color': charts.VERDICT_COLORS['amber'],
                'tooltip': t('chart.quick_tip_cost', size=pretty(cost_bytes), count=cost_count),
            })
        self.chart.set_stacked(
            t('chart.quick_title'),
            segments,
            total=total_cleanable,
            right_text=t('chart.quick_right', selected=pretty(selected), total=pretty(total_cleanable)) if total_cleanable else '',
            height=76,
            on_click=self.on_chart_click,
            empty_text=t('chart.quick_empty'),
            highlight_ratio=(selected / total_cleanable) if total_cleanable else None,
            highlight_color=charts.ACCENT,
        )

    def on_chart_click(self, key):
        if key == 'safe' and not self.busy:
            self.select_all(True)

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
            lines.append(t('quick.detail_blocked', reason=reason))
        if measured and measured.running:
            lines.append(t('quick.detail_running', procs=', '.join(measured.running)))
        if measured and measured.roots:
            shown = measured.roots[:3]
            more = t('quick.detail_more_roots', count=len(measured.roots) - 3) if len(measured.roots) > 3 else ''
            lines.append(t('quick.detail_locations', paths='; '.join(shown), more=more))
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
                windows.reveal(location)
        except OSError as error:
            messagebox.showerror(t('dialog.cannot_open'), str(error), parent=self.root)

    def clean(self):
        targets = [target for target in cleaners.CATALOG if target.key in self.checked and self.reason(target) is None]
        if not targets or self.cleanup_blocked():
            return
        excluded = (str(self.app.index_directory),)
        previous_status = self.status.get()

        def prepare():
            self.events.put(('status', t('quick.preparing_cleanup')))
            plans = []
            for target in targets:
                if self.cancel.is_set():
                    return
                plans.append(cleaners.prepare(target, self.cancel, excluded))
            self.events.put(('cleanup_plan', (plans, previous_status)))

        if self.run(prepare):
            self.clean_button.state(['disabled'])
            self.measure_button.state(['disabled'])

    def confirm_cleanup(self, plans, previous_status):
        if self.app.closing or not self.frame.winfo_exists():
            return
        if self.busy:
            self.root.after(10, lambda: self.confirm_cleanup(plans, previous_status))
            return
        self.status.set(previous_status)
        if self.cleanup_blocked():  # a scan or another cleanup started while the plan was being made
            return
        if not any(plan.files for plan in plans):
            details = [error for plan in plans for error in plan.errors]
            messagebox.showinfo(t('quick.confirm_title'), '\n'.join([t('quick.no_planned_items'), *details[:8]]),
                                parent=self.root)
            return
        lines = []
        total = 0
        for plan in plans:
            target = plan.target
            total += plan.size
            lines.append(f"{target.name} · {t('cleanup.estimated_size', size=pretty(plan.size))} · {target.method()}")
            lines.extend(f'    {path}' for path, _, _ in plan.roots)
            if plan.recycle_bin is not None:
                lines.append(f"    {t('quick.recycle_all_volumes')} · {t('cleanup.permanent')}")
            elif plan.files:
                lines.append(f"    {t('cleanup.permanent')}")
            if not plan.files:
                lines.append(f"    {t('quick.no_planned_items')}")
            lines.extend(f'    {error}' for error in plan.errors[:5])
        warning = t('quick.confirm_warning')
        if not confirm(self.root, self.px, t('quick.confirm_title'),
                       t('quick.confirm_heading', count=len(plans), size=pretty(total)),
                       lines, warning, t('quick.confirm_action')):
            return
        if self.app.job or self.app.closing:
            return
        hwnd = int(self.root.wm_frame(), 0)
        cleanup = CleanupReport('quick', [plan.target.key for plan in plans])

        def task():
            freed_total = 0
            report = []
            cleanup.begin_space((path for plan in plans for path, _, _ in plan.roots),
                                all_drives=any(plan.recycle_bin is not None for plan in plans))
            save_cache('quick', {})
            for index, plan in enumerate(plans):
                if self.cancel.is_set():
                    break
                target = plan.target
                cleanup.start(index)
                self.events.put(('cleaned', t('quick.cleaning', current=index + 1, total=len(plans), name=target.name)))

                def progress(path, freed, name=target.name):
                    self.events.put(('cleaned', t('quick.cleaning_progress', name=name, freed=pretty(freed), path=path)))

                freed, _, errors = cleaners.clean(plan, self.cancel, progress, hwnd)
                cleanup.finish(index, freed, errors, cancelled=self.cancel.is_set())
                freed_total += freed
                report.append((target.name, freed, errors))
            cleanup.finish_space()
            self.events.put(('report', (freed_total, report, cleanup)))

        if self.run(task, cleanup=cleanup):
            self.clean_button.state(['disabled'])
            self.measure_button.state(['disabled'])
            self.pending_keys = [plan.target.key for plan in plans]

    def poll(self):
        # Intercept the cleaning report so the dialog opens on the UI thread after the worker ends.
        try:
            while True:
                event, value = self.events.get_nowait()
                if self.app.closing:
                    continue
                if event == 'cleanup_plan':
                    self.pending_cleanup = value
                elif event == 'report':
                    self.pending_report = value
                elif event == 'error':
                    messagebox.showerror(t('dialog.aborted'), value, parent=self.root)
                elif event == 'idle':
                    self.finished()
                    self.app.page_finished()
                    if getattr(self, 'pending_cleanup', None):
                        preview, self.pending_cleanup = self.pending_cleanup, None
                        self.root.after(0, lambda: self.confirm_cleanup(*preview))
                    elif getattr(self, 'pending_report', None):
                        report, self.pending_report = self.pending_report, None
                        self.show_report(*report)
                        self.measure(set(self.pending_keys))
                else:
                    self.handle(event, value)
        except queue.Empty:
            pass
        if self.frame.winfo_exists():
            self.root.after(80, self.poll)

    def show_report(self, freed, report, cleanup):
        skipped = sum(len(errors) for _, _, errors in report)
        self.status.set(t('quick.report_status', freed=pretty(freed), skipped=skipped))
        lines = [f'{pretty(amount):>12}   {name}' + (t('quick.report_skipped', count=len(errors)) if errors else '')
                 for name, amount, errors in report]
        details = [error for _, _, errors in report for error in errors[:5]]
        show_cleanup_report(self.root, self.px, t('quick.report_freed', freed=pretty(freed)), cleanup, lines, details)


def show_cleanup_report(root, px, headline, cleanup, lines, errors):
    """The one window every cleanup ends with: what was done, the space and time it took, then what was not done."""
    dialog = tk.Toplevel(root)
    dialog.title(t('quick.report_title'))
    dialog.transient(root)
    dialog.geometry(f'{px(760)}x{px(440)}')
    dialog.minsize(px(520), px(280))
    panel = ttk.Frame(dialog, padding=px(16))
    panel.pack(fill='both', expand=True)
    ttk.Label(panel, text=headline, font=(ui_font(), 13, 'bold'), wraplength=px(720)).pack(anchor='w')
    ttk.Label(panel, text=cleanup.space_summary(), wraplength=px(720)).pack(anchor='w', pady=(4, 0))
    if errors:
        ttk.Label(panel, text=t('cleanup.report_not_done', count=len(errors)), foreground='#8a2b0c',
                  font=(ui_font(), BODY, 'bold')).pack(anchor='w', pady=(6, 0))
    close = ttk.Button(panel, text=t('btn.close'), command=dialog.destroy)
    close.pack(side='bottom', anchor='e', pady=(8, 0))
    close.focus_set()
    if errors:
        lines = [*lines, '', t('quick.report_examples'), *errors[:20]] if lines else list(errors[:20])
    box = ttk.Frame(panel)
    box.pack(fill='both', expand=True, pady=(8, 0))
    text = tk.Text(box, height=1, font=(ui_font(), BODY), bg=PANEL, fg=INK, wrap='none', padx=8, pady=8)
    bar = ttk.Scrollbar(box, orient='vertical', command=text.yview)
    text.configure(yscrollcommand=bar.set)
    bar.pack(side='right', fill='y')
    text.pack(fill='both', expand=True)
    text.insert('1.0', '\n'.join(lines))
    text.configure(state='disabled')
    dialog.bind('<Escape>', lambda _: dialog.destroy())
    return dialog


class ProjectArtifacts(Page):
    def __init__(self, parent, app):
        self.COLUMNS = (
            ('#0', t('projects.col_project'), 250, 'w'),
            ('label', t('projects.col_artifact'), 150, 'w'),
            ('size', t('projects.col_size'), 100, 'e'),
            ('idle', t('projects.col_idle'), 110, 'e'),
            ('rebuild', t('projects.col_rebuild'), 170, 'w'),
            ('path', t('projects.col_path'), 380, 'w'),
        )
        super().__init__(parent, app, t('projects.title'), t('projects.subtitle'))
        settings = load_settings()
        saved = [path for path in settings.get('project_roots', []) if os.path.isdir(path)]
        self.roots = saved or projects.auto_roots([path for path, fixed in app.drive_list if fixed])
        self.root_path = tk.StringVar()
        self.show_roots()
        self.days = tk.StringVar(value=str(settings.get('stale_days', 30)))
        self.found = {}
        self.checked = set()
        self.partial = False
        self.sort = ('size', True)
        self.stop_button = ttk.Button(self.actions, text=t('btn.stop'), command=self.cancel.set)
        self.stop_button.pack(side='right')
        self.stop_button.state(['disabled'])
        self.find_button = ttk.Button(self.actions, text=t('projects.btn_start'), style='Primary.TButton', command=self.start)
        self.find_button.pack(side='right', padx=6)
        ttk.Button(self.actions, text=t('projects.btn_auto_scope'), command=self.auto_scope).pack(side='right')
        ttk.Button(self.actions, text=t('projects.btn_one_folder'), command=lambda: self.choose(replace=True)).pack(side='right', padx=6)
        ttk.Button(self.actions, text=t('projects.btn_add_folder'), command=self.choose).pack(side='right')

        scope = tk.Frame(self.frame, bg=BG)
        scope.pack(fill='x', pady=(0, 4))
        ttk.Label(scope, text=t('projects.label_scope')).pack(side='left', anchor='n')
        self.scope_label = ttk.Label(scope, textvariable=self.root_path, foreground=INK, font=(ui_font(), BODY, 'bold'),
                                     wraplength=self.px(900), justify='left')
        self.scope_label.pack(side='left', padx=(6, 0), fill='x', expand=True)
        options = tk.Frame(self.frame, bg=BG)
        options.pack(fill='x', pady=(0, 6))
        ttk.Label(options, text=t('projects.label_over')).pack(side='left')
        entry = ttk.Entry(options, textvariable=self.days, width=5)
        entry.pack(side='left', padx=4)
        entry.bind('<Return>', lambda _: self.check_stale())
        ttk.Label(options, text=t('projects.label_stale_days')).pack(side='left')
        ttk.Button(options, text=t('projects.btn_check_stale'), command=self.check_stale).pack(side='left', padx=8)
        legend = tk.Frame(options, bg=BG)
        legend.pack(side='right')
        chip(legend, *LEVELS['safe'][:2], t('projects.legend_stale'))
        chip(legend, *LEVELS['cost'][:2], t('projects.legend_recent'))

        self.chart = charts.ChartCanvas(self.frame, height=76)
        self.chart.pack(fill='x', pady=(0, 6))

        bottom = self.footer()
        row = ttk.Frame(bottom)
        row.pack(fill='x', before=self.progress, pady=(6, 0))
        self.summary = tk.Label(row, bg=BG, fg=INK, font=(ui_font(), 10, 'bold'), anchor='w')
        self.summary.pack(side='left')
        self.delete_button = ttk.Button(row, text=t('projects.btn_delete'), style='Primary.TButton', command=self.delete)
        self.delete_button.pack(side='right')
        ttk.Button(row, text=t('btn.clear_all'), command=lambda: self.set_all(False)).pack(side='right', padx=6)
        ttk.Button(row, text=t('btn.select_all'), command=lambda: self.set_all(True)).pack(side='right')
        ttk.Button(row, text=t('btn.open_explorer'), command=self.reveal).pack(side='right', padx=6)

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
        self.status.set(t('projects.status_initial'))
        when, data = load_cache('projects')
        if data:
            self.partial = cache_partial('projects')
            for values in data.get('items', []):
                try:
                    item = projects.Artifact(**values)
                except TypeError:
                    continue
                iid = self.tree.insert('', 'end', text='', values=())
                self.found[iid] = item
            for iid in self.found:
                self.render(iid)
            self.resort()
            self.update_summary()
            self.status.set(t('projects.cached_status', when=stamp(when)))

    def show_roots(self):
        self.root_path.set('; '.join(self.roots) if self.roots else t('projects.no_roots'))

    def auto_scope(self):
        if self.busy:
            return
        self.roots = projects.auto_roots([path for path, fixed in self.app.drive_list if fixed])
        save_settings(project_roots=self.roots)
        self.show_roots()

    def remember(self):
        save_cache('projects', {'root': self.root_path.get(),
                                'items': [asdict(item) for item in self.found.values()]}, partial=self.partial)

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
            messagebox.showinfo(t('projects.no_scope_title'), t('projects.no_scope_msg'), parent=self.root)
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
                self.events.put(('status', t('projects.searching', path=path)))

        def task():
            if roots:
                self.events.put(('status', t('projects.searching', path=roots[0])))
                projects.find_many(roots, self.cancel, lambda item: self.events.put(('found', item)), progress, excluded)
            label = t('projects.stopped') if self.cancel.is_set() else t('projects.done_label')
            self.events.put(('done', t('projects.elapsed', label=label, seconds=time.monotonic() - started)))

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
            iid = self.tree.insert('', 'end', text='', values=())
            self.found[iid] = value
            self.render(iid)
            self.update_summary()
        elif event == 'done':
            self.partial = self.cancel.is_set()
            self.resort()
            self.remember()
            count = len(self.found)
            self.status.set(t('projects.done_status', head=value, count=count,
                              size=pretty(sum(item.size for item in self.found.values())), days=self.stale_days()))
        elif event == 'deleted':
            iid, ok = value
            if ok and iid in self.found:
                self.checked.discard(self.found.pop(iid).path)
                self.tree.delete(iid)
            self.update_summary()
        elif event == 'report':
            freed, done, errors, cleanup = value
            self.remember()
            headline = t('projects.delete_done', freed=pretty(freed), errors=len(errors))
            self.status.set(headline + '\n' + cleanup.space_summary())
            show_cleanup_report(self.root, self.px, headline, cleanup,
                                [f'{pretty(size):>12}   {path}' for path, size in done], errors)

    def render(self, iid):
        item = self.found[iid]
        stale = item.idle_days >= self.stale_days()
        mark = ON if item.path in self.checked else OFF
        name = os.path.basename(item.project) or item.project
        idle = t('projects.idle_today') if item.idle_days == 0 else t('projects.idle_days', days=item.idle_days)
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
        self.summary.configure(text=t('projects.summary', count=len(chosen), selected=pretty(sum(item.size for item in chosen)),
                                      total=pretty(total)))
        self.delete_button.state(['!disabled'] if chosen and not self.busy else ['disabled'])
        self.update_chart()

    def update_chart(self):
        days = self.stale_days()
        buckets = {}
        total = stale_total = selected_total = 0
        for item in self.found.values():
            sz = item.size
            is_stale = item.idle_days >= days
            total += sz
            if is_stale:
                stale_total += sz
            if item.path in self.checked:
                selected_total += sz
            prev_sz, prev_cnt, prev_stale = buckets.get(item.stack, (0, 0, 0))
            buckets[item.stack] = (prev_sz + sz, prev_cnt + 1, prev_stale + (sz if is_stale else 0))
        ordered = sorted(buckets.items(), key=lambda kv: kv[1][0], reverse=True)
        if len(ordered) > 5:
            top = ordered[:5]
            rest = ordered[5:]
            ordered = [
                *top,
                (t('chart.other'), (
                    sum(v[0] for _, v in rest),
                    sum(v[1] for _, v in rest),
                    sum(v[2] for _, v in rest),
                )),
            ]
        segments = [
            {
                'key': stack,
                'label': f'{stack} ({pretty(sz)})',
                'value': sz,
                'color': charts.PALETTE[i % len(charts.PALETTE)],
                'tooltip': t('chart.projects_tip', stack=stack, size=pretty(sz), count=cnt, stale=pretty(stale_sz)),
            }
            for i, (stack, (sz, cnt, stale_sz)) in enumerate(ordered)
        ]
        self.chart.set_stacked(
            t('chart.projects_title'),
            segments,
            total=total,
            right_text=t('chart.projects_right', stale=pretty(stale_total), total=pretty(total)) if total else '',
            height=76,
            empty_text=t('chart.projects_empty'),
            highlight_ratio=(selected_total / total) if total else None,
            highlight_color=charts.ACCENT,
        )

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
                messagebox.showerror(t('dialog.cannot_open'), str(error), parent=self.root)

    def delete(self):
        chosen = [(iid, item) for iid, item in self.found.items() if item.path in self.checked]
        if not chosen or self.cleanup_blocked():
            return
        total = sum(item.size for _, item in chosen)
        heavy = sum(1 for _, item in chosen if item.heavy)
        lines = [f"{item.label} · {t('cleanup.estimated_size', size=pretty(item.size))} · {t('cleanup.permanent')}\n"
                 f"    {item.path}\n    {t('cleanup.rebuild', method=item.rebuild)}"
                 for _, item in chosen]
        heavy_text = t('projects.confirm_heavy', count=heavy) if heavy else ''
        warning = t('projects.confirm_warning', heavy=heavy_text)
        if not confirm(self.root, self.px, t('projects.confirm_title'),
                       t('projects.confirm_heading', count=len(chosen), size=pretty(total)),
                       lines, warning, t('projects.confirm_action')):
            return

        cleanup = CleanupReport('projects', [item.path for _, item in chosen])

        def task():
            errors = []
            done = []
            freed = 0
            cleanup.begin_space(item.path for _, item in chosen)
            save_cache('projects', {})
            for index, (iid, item) in enumerate(chosen):
                if self.cancel.is_set():
                    break
                cleanup.start(index)
                self.events.put(('status', t('projects.deleting', current=index + 1, total=len(chosen), path=item.path)))
                previous_errors = len(errors)
                ok = projects.delete(item.path, errors)
                freed += item.size if ok else 0
                if ok:
                    done.append((item.path, item.size))
                cleanup.finish(index, item.size if ok else 0, errors[previous_errors:])
                self.events.put(('deleted', (iid, ok)))
            cleanup.finish_space()
            self.events.put(('report', (freed, done, errors, cleanup)))

        if self.run(task, cleanup=cleanup):
            self.delete_button.state(['disabled'])
            self.stop_button.state(['!disabled'])
