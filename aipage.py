"""AI model inventory page: one row per model, with duplicate detection."""

import os
import subprocess
import time
import tkinter as tk
from contextlib import nullcontext
from pathlib import Path
from tkinter import messagebox, ttk

import aimodels
import charts
import engine
import windows
from devpages import (BG, INK, LEVELS, OFF, ON, CleanupReport, Page, cache_partial, chip, confirm, load_cache, pretty,
                      save_cache, show_cleanup_report, stamp, ui_font)
from i18n import t


class AiModels(Page):
    def __init__(self, parent, app):
        self.COLUMNS = (
            ('#0', t('ai.col_model'), 420, 'w'),
            ('source', t('ai.col_source'), 110, 'w'),
            ('category', t('ai.col_category'), 110, 'w'),
            ('size', t('ai.col_size'), 100, 'e'),
            ('mtime', t('ai.col_mtime'), 100, 'e'),
            ('state', t('ai.col_state'), 190, 'w'),
            ('path', t('ai.col_path'), 420, 'w'),
        )
        super().__init__(parent, app, t('ai.title'), t('ai.subtitle'))
        self.found = {}
        self.checked = set()
        self.sort = ('size', True)
        self.loaded = False
        self.partial = False
        self.find_button = ttk.Button(self.actions, text=t('ai.btn_rescan'), style='Primary.TButton', command=self.start)
        self.find_button.pack(side='right')
        legend = tk.Frame(self.frame, bg=BG)
        legend.pack(fill='x', pady=(0, 6))
        chip(legend, *LEVELS['safe'][:2], t('ai.legend_dup'))
        chip(legend, *LEVELS['cost'][:2], t('ai.legend_redownload'))
        self._filter_options = [
            ('all', t('ai.filter_all')),
            ('Hugging Face', 'Hugging Face'),
            ('Ollama', 'Ollama'),
            ('LM Studio', 'LM Studio'),
            ('ComfyUI / SD', 'ComfyUI / SD'),
            ('PyTorch Hub', 'PyTorch Hub'),
            ('duplicates', t('ai.filter_dupes')),
        ]
        self._label_to_filter = {label: code for code, label in self._filter_options}
        self.filter = tk.StringVar(value=t('ai.filter_all'))
        select = ttk.Combobox(legend, textvariable=self.filter, state='readonly', width=18,
                              values=[label for _, label in self._filter_options])
        select.pack(side='right')
        select.bind('<<ComboboxSelected>>', lambda _: self.resort())
        ttk.Label(legend, text=t('label.show')).pack(side='right', padx=6)

        self.chart = charts.ChartCanvas(self.frame, height=76)
        self.chart.pack(fill='x', pady=(0, 6))

        bottom = self.footer()
        row = ttk.Frame(bottom)
        row.pack(fill='x', before=self.progress, pady=(6, 0))
        self.summary = tk.Label(row, bg=BG, fg=INK, font=(ui_font(), 10, 'bold'), anchor='w')
        self.summary.pack(side='left')
        self.delete_button = ttk.Button(row, text=t('ai.btn_remove'), style='Primary.TButton', command=self.delete)
        self.delete_button.pack(side='right')
        ttk.Button(row, text=t('btn.clear_all'), command=self.clear).pack(side='right', padx=6)
        ttk.Button(row, text=t('btn.open_explorer'), command=self.reveal).pack(side='right')
        self.detail = ttk.Label(bottom, foreground=INK, wraplength=self.px(900), justify='left')
        self.detail.pack(fill='x', before=row, pady=(6, 0))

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
        self.tree.bind('<<TreeviewSelect>>', lambda _: self.describe())
        self.tree.bind('<Double-1>', lambda _: self.reveal())
        when, data = load_cache('aimodels')
        models = aimodels.load_inventory(data)
        if models is not None:
            self.loaded = True
            self.partial = cache_partial('aimodels')
            for model in models:
                self.add(model)
            self.resort()
            self.status.set(t('ai.cached_status', when=stamp(when)))
        self.update_summary()

    def ensure(self):
        """Search automatically the first time the page opens with nothing cached."""
        if not self.loaded and not self.busy:
            self.loaded = True
            self.start()

    def start(self):
        if self.busy or self.app.closing:
            return
        drives = [path for path, fixed in self.app.drive_list if fixed]
        self.found.clear()
        self.checked.clear()
        self.tree.delete(*self.tree.get_children())
        collected = []

        def emit(model):
            collected.append(model)
            self.events.put(('found', model))

        def task():
            aimodels.find(drives, self.cancel, emit, lambda text: self.events.put(('status', text)))
            self.partial = self.cancel.is_set()
            self.save_inventory(collected, partial=self.partial)
            total = sum(model.size for model in collected)
            self.events.put(('status', t('ai.found_status', count=len(collected), size=pretty(total), when=stamp(time.time()))))

        if self.run(task):
            self.find_button.state(['disabled'])
            self.delete_button.state(['disabled'])

    def finished(self):
        super().finished()
        self.find_button.state(['!disabled'])
        self.resort()

    @staticmethod
    def save_inventory(models, *, partial=False):
        save_cache('aimodels', {'version': 2, 'models': [model.to_json() for model in models]}, partial=partial)

    def handle(self, event, value):
        if event == 'status':
            self.status.set(value)
        elif event == 'found':
            self.add(value)
            if len(self.found) % 20 == 0:
                self.update_summary()
        elif event == 'removed':
            iid, ok = value
            if ok and iid in self.found:
                self.found.pop(iid)
                self.checked.discard(iid)
                self.tree.delete(iid)
        elif event == 'report':
            recycled, removed, done, errors, cleanup = value
            aimodels.mark_duplicates(list(self.found.values()))
            headline = t('ai.removed_status', recycled=pretty(recycled), removed=pretty(removed), errors=len(errors))
            self.status.set(headline + '\n' + cleanup.space_summary())
            show_cleanup_report(self.root, self.px, headline, cleanup,
                                [f'{pretty(size):>12}   {name}' for name, size in done], errors)

    def add(self, model):
        iid = self.tree.insert('', 'end', text='')
        self.found[iid] = model
        self.render(iid)

    def unused(self):
        try:
            rows = self.app.models_db.execute("SELECT path FROM models WHERE status IN ('unused', '未找到直接引用')").fetchall()
            return {os.path.normcase(row[0]) for row in rows}
        except Exception:
            return set()

    def render(self, iid, unused=None):
        model = self.found[iid]
        mark = ON if iid in self.checked else OFF
        if model.duplicate_of:
            state, tag = t('ai.state_dup'), 'safe'
        elif unused and os.path.normcase(model.path) in unused:
            state, tag = t('ai.state_unused'), 'cost'
        else:
            state, tag = t('ai.state_redownload'), 'cost'
        self.tree.item(iid, text=f'{mark}  {model.name}', tags=(tag,), values=(
            model.source, model.category, pretty(model.size),
            time.strftime('%Y-%m-%d', time.localtime(model.mtime)) if model.mtime else '', state, model.path))

    def resort(self):
        key, descending = self.sort
        fields = {'#0': lambda m: m.name.lower(), 'source': lambda m: m.source, 'category': lambda m: m.category,
                  'size': lambda m: m.size, 'mtime': lambda m: m.mtime, 'state': lambda m: bool(m.duplicate_of),
                  'path': lambda m: m.path.lower()}
        choice = self._label_to_filter.get(self.filter.get(), 'all')
        visible = []
        for iid, model in self.found.items():
            src_match = model.source == choice or (choice == 'ComfyUI / SD' and model.source == 'ComfyUI／SD')
            if choice == 'all' or src_match or (choice == 'duplicates' and model.duplicate_of):
                visible.append(iid)
            else:
                self.tree.detach(iid)
        unused = self.unused()
        for index, iid in enumerate(sorted(visible, key=lambda iid: fields[key](self.found[iid]), reverse=descending)):
            self.tree.move(iid, '', index)
            self.render(iid, unused)
        self.update_summary()

    def sort_by(self, key):
        self.sort = (key, not self.sort[1] if self.sort[0] == key else key in ('size', 'mtime'))
        self.resort()

    def update_summary(self):
        chosen = [self.found[iid] for iid in self.checked if iid in self.found]
        total = sum(model.size for model in self.found.values())
        duplicates = sum(model.size for model in self.found.values() if model.duplicate_of)
        extra = t('ai.summary_dup', size=pretty(duplicates)) if duplicates else ''
        self.summary.configure(text=t('ai.summary', count=len(chosen), selected=pretty(sum(m.size for m in chosen)),
                                      total_count=len(self.found), total_size=pretty(total), extra=extra))
        self.delete_button.state(['!disabled'] if chosen and not self.busy else ['disabled'])
        self.update_chart()

    def update_chart(self):
        buckets = {}
        for m in self.found.values():
            src = 'ComfyUI / SD' if m.source == 'ComfyUI／SD' else m.source
            prev_sz, prev_cnt = buckets.get(src, (0, 0))
            buckets[src] = (prev_sz + m.size, prev_cnt + 1)
        ordered = sorted(buckets.items(), key=lambda kv: kv[1][0], reverse=True)
        total = sum(m.size for m in self.found.values())
        duplicates = sum(m.size for m in self.found.values() if m.duplicate_of)
        current = self._label_to_filter.get(self.filter.get(), 'all')
        segments = [
            {
                'key': src,
                'label': f'{src} ({pretty(sz)})',
                'value': sz,
                'color': charts.PALETTE[i % len(charts.PALETTE)],
                'active': current == src,
                'tooltip': t('chart.ai_tip', source=src, size=pretty(sz), count=cnt,
                             pct=(sz / total * 100 if total else 0.0)),
            }
            for i, (src, (sz, cnt)) in enumerate(ordered)
        ]
        if duplicates:
            right_text = t('chart.ai_right', total=pretty(total), dupes=pretty(duplicates))
        elif total:
            right_text = t('chart.ai_right_nodup', total=pretty(total))
        else:
            right_text = ''
        self.chart.set_stacked(
            t('chart.ai_title'),
            segments,
            total=total,
            right_text=right_text,
            height=76,
            on_click=self.on_chart_click,
            empty_text=t('chart.ai_empty'),
        )

    def on_chart_click(self, source):
        if self._label_to_filter.get(self.filter.get(), 'all') == source:
            self.filter.set(t('ai.filter_all'))
        elif source in self._label_to_filter:
            self.filter.set(source)
        self.resort()

    def click(self, event):
        iid = self.tree.identify_row(event.y)
        if iid and self.tree.identify_column(event.x) == '#0':
            self.toggle(iid)

    def toggle(self, iid):
        if not iid or self.busy or iid not in self.found:
            return
        (self.checked.discard if iid in self.checked else self.checked.add)(iid)
        self.render(iid, self.unused())
        self.update_summary()

    def clear(self):
        self.checked.clear()
        self.resort()

    def describe(self):
        model = self.found.get(self.tree.focus())
        if not model:
            self.detail.configure(text='')
            return
        text = model.note
        if model.duplicate_of:
            text += t('ai.detail_dup', path=model.duplicate_of)
        self.detail.configure(text=text)

    def reveal(self):
        model = self.found.get(self.tree.focus())
        if not model:
            return
        try:
            if os.path.isdir(model.path):
                os.startfile(model.path)
            else:
                windows.reveal(model.path)
        except OSError as error:
            messagebox.showerror(t('dialog.cannot_open'), str(error), parent=self.root)

    def delete(self):
        chosen = [(iid, self.found[iid]) for iid in self.checked if iid in self.found]
        if not chosen or self.cleanup_blocked():
            return
        total = sum(model.size for _, model in chosen)
        lines = []
        for _, model in chosen:
            action = t('cleanup.permanent' if model.remove == 'ollama' else 'cleanup.to_recycle')
            estimate = t('cleanup.estimated_size', size=pretty(model.size))
            lines.append(f'{model.source} · {model.name} · {estimate} · {action}\n    {model.path}')
        warning = t('ai.confirm_warning')
        if not confirm(self.root, self.px, t('ai.confirm_title'),
                       t('ai.confirm_heading', count=len(chosen), size=pretty(total)),
                       lines, warning, t('ai.confirm_action')):
            return
        hwnd = int(self.root.wm_frame(), 0)
        inventory = self.found.copy()
        groups = {key: copies for key, copies in aimodels.duplicate_groups(inventory.values()).items()
                  if len({tuple(copy.file_id) for copy in copies}) > 1}
        selected = {os.path.normcase(model.path) for _, model in chosen}
        cleanup = CleanupReport('ai', [model.path for _, model in chosen])

        def task():
            errors, done, recycled, removed = [], [], 0, 0
            cleanup.begin_space(model.path for _, model in chosen)
            for index, (iid, model) in enumerate(chosen):
                if self.cancel.is_set():
                    break
                cleanup.start(index)
                self.events.put(('status', t('ai.removing', current=index + 1, total=len(chosen), name=model.name)))
                try:
                    if model.remove == 'ollama':
                        aimodels.remove_ollama(model)
                        removed += model.size
                    else:
                        key = (Path(model.path).name.casefold(), model.size, model.digest)
                        copies = groups.get(key, ())
                        verification = (aimodels.verified_removal(model, copies, selected, self.cancel)
                                        if copies else nullcontext())
                        with verification:
                            windows.recycle(model.path, hwnd)
                        recycled += model.size
                    inventory.pop(iid)
                    done.append((model.name, model.size))
                    cleanup.finish(index, model.size, ())
                    self.events.put(('removed', (iid, True)))
                except engine.Cancelled:
                    break
                except (OSError, subprocess.SubprocessError) as error:
                    detail = f'{model.name}\n{error}'
                    errors.append(detail)
                    cleanup.finish(index, 0, (detail,))
                    self.events.put(('removed', (iid, False)))
            self.save_inventory(inventory.values(), partial=self.partial)
            cleanup.finish_space()
            self.events.put(('report', (recycled, removed, done, errors, cleanup)))

        if not self.app.job and self.run(task, cleanup=cleanup):
            self.delete_button.state(['disabled'])
