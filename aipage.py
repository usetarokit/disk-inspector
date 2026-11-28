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
import i18n
import modelmap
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
            ('family', t('ai.col_family'), 130, 'w'),
            ('size', t('ai.col_size'), 100, 'e'),
            ('mtime', t('ai.col_mtime'), 100, 'e'),
            ('state', t('ai.col_state'), 190, 'w'),
            ('path', t('ai.col_path'), 420, 'w'),
        )
        super().__init__(parent, app, t('ai.title'), t('ai.subtitle'))
        self.found = {}
        self.checked = set()
        self.sort = ('size', True)
        self.group = None  # the treemap group being drilled into, or None for all groups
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
        select.bind('<<ComboboxSelected>>', lambda _: self.leave_group())
        ttk.Label(legend, text=t('label.show')).pack(side='right', padx=6)

        options = ttk.Frame(self.frame)
        options.pack(fill='x', pady=(0, 6))
        group_options = [('kind', t('kind.by_kind')), ('family', t('kind.by_family')), ('source', t('kind.by_source'))]
        self._label_to_mode = {label: code for code, label in group_options}
        ttk.Label(options, text=t('kind.group_by')).pack(side='left', padx=(0, 6))
        self.group_mode = tk.StringVar(value=group_options[0][1])
        grouping = ttk.Combobox(options, textvariable=self.group_mode, state='readonly', width=18,
                                values=[label for _, label in group_options])
        grouping.pack(side='left')
        grouping.bind('<<ComboboxSelected>>', lambda _: self.leave_group())
        self.back_button = ttk.Button(options, text=t('kind.back'), command=self.leave_group)
        self.hide_comfy = tk.BooleanVar(value=bool(i18n.read_settings().get('ai_hide_comfy', False)))
        self.comfy_check = ttk.Checkbutton(options, text=t('ai.hide_comfy'), variable=self.hide_comfy,
                                           command=self.toggle_comfy)
        self.comfy_check.pack(side='right')

        self.chart = charts.ChartCanvas(self.frame, height=76)
        self.chart.pack(fill='x', pady=(0, 6))

        bottom = self.footer()
        row = ttk.Frame(bottom)
        row.pack(fill='x', before=self.progress, pady=(6, 0))
        self.summary = tk.Label(row, bg=BG, fg=INK, font=(ui_font(), 10, 'bold'), anchor='w', justify='left',
                                width=1)
        self.delete_button = ttk.Button(row, text=t('ai.btn_remove'), style='Primary.TButton', command=self.delete)
        self.delete_button.pack(side='right')
        ttk.Button(row, text=t('btn.clear_all'), command=self.clear).pack(side='right', padx=6)
        ttk.Button(row, text=t('btn.open_explorer'), command=self.reveal).pack(side='right')
        # Packed last so a long summary wraps in the space left over instead of squeezing the buttons.
        self.summary.pack(side='left', fill='x', expand=True)
        self.summary.bind('<Configure>', lambda e: self.summary.configure(wraplength=max(1, e.width - 8)))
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
    def save_inventory(models, *, partial=False, when=None):
        save_cache('aimodels', {'version': 2, 'models': [model.to_json() for model in models]}, partial=partial,
                   when=when)

    def forget(self, paths):
        """Drop rows for files another page has just removed."""
        gone = [iid for iid, model in self.found.items() if os.path.normcase(model.path) in paths]
        for iid in gone:
            self.found.pop(iid)
            self.checked.discard(iid)
            self.tree.delete(iid)
        if gone:
            aimodels.mark_duplicates(list(self.found.values()))
            self.resort()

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
                model = self.found.pop(iid)
                self.checked.discard(iid)
                self.tree.delete(iid)
                self.app.forget_comfy_models({os.path.normcase(model.path)})
                self.update_summary()  # the totals and the map shrink as each model goes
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
        if self.hidden(model):
            self.tree.detach(iid)

    def hidden(self, model):
        return self.hide_comfy.get() and modelmap.is_comfy(model)

    def shown(self):
        return [(iid, model) for iid, model in self.found.items() if not self.hidden(model)]

    def toggle_comfy(self):
        i18n.update_settings(ai_hide_comfy=self.hide_comfy.get())
        # A row that cannot be seen must not stay ticked for removal.
        self.checked = {iid for iid in self.checked if iid in self.found and not self.hidden(self.found[iid])}
        if self.hide_comfy.get() and self._label_to_filter.get(self.filter.get()) == 'ComfyUI / SD':
            self.filter.set(t('ai.filter_all'))
        self.leave_group()

    def mode(self):
        return self._label_to_mode.get(self.group_mode.get(), 'kind')

    @staticmethod
    def source_of(model):
        return 'ComfyUI / SD' if modelmap.is_comfy(model) else model.source

    def group_of(self, model):
        mode = self.mode()
        if mode == 'kind':
            return modelmap.model_kind(model)
        if mode == 'family':
            return modelmap.family(model.name, model.path)
        return self.source_of(model)

    def group_label(self, code):
        mode = self.mode()
        if mode == 'kind':
            return modelmap.kind_label(code)
        return modelmap.family_label(code) if mode == 'family' else code

    def filtered(self):
        """Rows passing the checkbox and the source filter, before any treemap group is chosen."""
        choice = self._label_to_filter.get(self.filter.get(), 'all')
        return [(iid, model) for iid, model in self.shown()
                if choice == 'all' or (choice == 'duplicates' and model.duplicate_of)
                or choice == self.source_of(model)]

    def leave_group(self):
        self.group = None
        self.resort()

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
            model.source, modelmap.kind_label(modelmap.model_kind(model)),
            modelmap.family_label(modelmap.family(model.name, model.path)), pretty(model.size),
            time.strftime('%Y-%m-%d', time.localtime(model.mtime)) if model.mtime else '', state, model.path))

    def resort(self):
        key, descending = self.sort
        fields = {'#0': lambda m: m.name.lower(), 'source': lambda m: m.source,
                  'category': lambda m: modelmap.kind_label(modelmap.model_kind(m)),
                  'family': lambda m: modelmap.family(m.name, m.path).lower(),
                  'size': lambda m: m.size, 'mtime': lambda m: m.mtime, 'state': lambda m: bool(m.duplicate_of),
                  'path': lambda m: m.path.lower()}
        # A group that no longer has members (after a removal or a filter change) drops back to all groups.
        if self.group is not None and not any(self.group_of(m) == self.group for _, m in self.filtered()):
            self.group = None
        visible = [iid for iid, model in self.filtered() if self.group is None or self.group_of(model) == self.group]
        if self.found:
            self.tree.detach(*self.found)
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
        models = [model for _, model in self.shown()]
        total = sum(model.size for model in models)
        duplicates = sum(model.size for model in models if model.duplicate_of)
        extra = t('ai.summary_dup', size=pretty(duplicates)) if duplicates else ''
        hidden = [model for model in self.found.values() if self.hidden(model)]
        if hidden:
            extra += t('ai.summary_hidden', count=len(hidden), size=pretty(sum(model.size for model in hidden)))
        self.summary.configure(text=t('ai.summary', count=len(chosen), selected=pretty(sum(m.size for m in chosen)),
                                      total_count=len(models), total_size=pretty(total), extra=extra))
        self.delete_button.state(['!disabled'] if chosen and not self.busy else ['disabled'])
        self.update_chart()

    def update_chart(self):
        rows = self.filtered()
        mode = self.mode()
        entries = [(self.group_of(model), model.name, model.size, iid) for iid, model in rows]
        tiles = modelmap.group_tiles(mode, entries, self.group_label, pretty)
        title = t('kind.chart_title')
        members = [entry for entry in entries if entry[0] == self.group]
        if self.group is not None and members:
            codes = [tile['key'][1] for tile in tiles]
            tiles = modelmap.model_tiles(members, modelmap.color_for(mode, self.group, codes), pretty)
            title = t('kind.chart_group_title', group=self.group_label(self.group))
            entries = members
            self.back_button.pack(side='left', padx=(8, 0))
        else:
            self.back_button.pack_forget()
        total = sum(entry[2] for entry in entries)
        duplicates = sum(self.found[entry[3]].size for entry in entries if self.found[entry[3]].duplicate_of)
        if duplicates:
            right_text = t('chart.ai_right', total=pretty(total), dupes=pretty(duplicates))
        elif total:
            right_text = t('chart.ai_right_nodup', total=pretty(total))
        else:
            right_text = ''
        self.chart.set_treemap(title, tiles, right_text=right_text, height=modelmap.map_height(self.root),
                               on_click=self.on_chart_click, empty_text=t('chart.ai_empty'))

    def on_chart_click(self, key):
        what, value = key
        if what == 'group':
            self.group = value
            self.resort()
        elif value in self.found:
            self.tree.selection_set(value)
            self.tree.focus(value)
            self.tree.see(value)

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
