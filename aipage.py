"""AI model inventory page: one row per model, with duplicate detection."""

import os
import subprocess
import time
import tkinter as tk
from tkinter import messagebox, ttk

import aimodels
import windows
from devpages import (BG, FONT, INK, LEVELS, OFF, ON, Page, chip, confirm, load_cache, pretty, save_cache,
                      stamp)


class AiModels(Page):
    COLUMNS = (('#0', '模型', 420, 'w'), ('source', '來源', 110, 'w'), ('category', '類別', 110, 'w'),
               ('size', '大小', 100, 'e'), ('mtime', '最後變動', 100, 'e'), ('state', '判斷', 190, 'w'),
               ('path', '位置', 420, 'w'))

    def __init__(self, parent, app):
        super().__init__(parent, app, 'AI 模型',
                         '一個模型一列：Hugging Face 快取、Ollama、LM Studio、ComfyUI／SD 模型資料夾和 PyTorch Hub。'
                         '同名同大小的重複模型標綠色，可以刪；橘色是你下載的模型，刪了要重新下載。')
        self.found = {}
        self.checked = set()
        self.sort = ('size', True)
        self.loaded = False
        self.find_button = ttk.Button(self.actions, text='重新尋找', style='Primary.TButton', command=self.start)
        self.find_button.pack(side='right')
        legend = tk.Frame(self.frame, bg=BG)
        legend.pack(fill='x', pady=(0, 6))
        chip(legend, *LEVELS['safe'][:2], '● 重複副本，可刪')
        chip(legend, *LEVELS['cost'][:2], '● 刪了要重新下載')
        self.filter = tk.StringVar(value='全部來源')
        select = ttk.Combobox(legend, textvariable=self.filter, state='readonly', width=16,
                              values=('全部來源', 'Hugging Face', 'Ollama', 'LM Studio', 'ComfyUI／SD', 'PyTorch Hub', '只看重複'))
        select.pack(side='right')
        select.bind('<<ComboboxSelected>>', lambda _: self.resort())
        ttk.Label(legend, text='顯示').pack(side='right', padx=6)

        bottom = self.footer()
        row = ttk.Frame(bottom)
        row.pack(fill='x', before=self.progress, pady=(6, 0))
        self.summary = tk.Label(row, bg=BG, fg=INK, font=(FONT, 12, 'bold'), anchor='w')
        self.summary.pack(side='left')
        self.delete_button = ttk.Button(row, text='移除已勾選…', style='Primary.TButton', command=self.delete)
        self.delete_button.pack(side='right')
        ttk.Button(row, text='全部取消', command=self.clear).pack(side='right', padx=6)
        ttk.Button(row, text='在總管開啟', command=self.reveal).pack(side='right')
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
        if data:
            self.loaded = True
            for values in data:
                try:
                    self.add(aimodels.Model(**values))
                except TypeError:
                    continue
            self.resort()
            self.status.set(f'顯示 {stamp(when)} 的結果。按「重新尋找」更新。')
        self.update_summary()

    def ensure(self):
        """Search automatically the first time the page opens with nothing cached."""
        if not self.loaded and not self.busy:
            self.loaded = True
            self.start()

    def start(self):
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
            save_cache('aimodels', [model.to_json() for model in collected])
            total = sum(model.size for model in collected)
            self.events.put(('status', f'找到 {len(collected):,} 個模型 · 共 {pretty(total)} · {stamp(time.time())}'))

        if self.run(task):
            self.find_button.state(['disabled'])
            self.delete_button.state(['disabled'])

    def finished(self):
        super().finished()
        self.find_button.state(['!disabled'])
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
                self.found.pop(iid)
                self.checked.discard(iid)
                self.tree.delete(iid)
        elif event == 'report':
            freed, errors = value
            save_cache('aimodels', [model.to_json() for model in self.found.values()])
            self.status.set(f'已移除 {pretty(freed)} · 未完成 {len(errors):,} 項。移到資源回收筒的要清空回收筒才會釋出空間。')
            if errors:
                messagebox.showinfo('部分項目未移除', '\n\n'.join(errors[:10]), parent=self.root)

    def add(self, model):
        iid = self.tree.insert('', 'end', text='')
        self.found[iid] = model
        self.render(iid)

    def unused(self):
        try:
            rows = self.app.models_db.execute("SELECT path FROM models WHERE status='未找到直接引用'").fetchall()
            return {os.path.normcase(row[0]) for row in rows}
        except Exception:
            return set()

    def render(self, iid, unused=None):
        model = self.found[iid]
        mark = ON if iid in self.checked else OFF
        if model.duplicate_of:
            state, tag = '重複副本，可刪', 'safe'
        elif unused and os.path.normcase(model.path) in unused:
            state, tag = '工作流中沒找到引用', 'cost'
        else:
            state, tag = '刪了要重新下載', 'cost'
        self.tree.item(iid, text=f'{mark}  {model.name}', tags=(tag,), values=(
            model.source, model.category, pretty(model.size),
            time.strftime('%Y-%m-%d', time.localtime(model.mtime)) if model.mtime else '', state, model.path))

    def resort(self):
        key, descending = self.sort
        fields = {'#0': lambda m: m.name.lower(), 'source': lambda m: m.source, 'category': lambda m: m.category,
                  'size': lambda m: m.size, 'mtime': lambda m: m.mtime, 'state': lambda m: bool(m.duplicate_of),
                  'path': lambda m: m.path.lower()}
        choice = self.filter.get()
        visible = []
        for iid, model in self.found.items():
            if choice == '全部來源' or model.source == choice or (choice == '只看重複' and model.duplicate_of):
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
        extra = f' · 其中重複 {pretty(duplicates)}' if duplicates else ''
        self.summary.configure(text=f'已勾選 {len(chosen):,} 個 · {pretty(sum(m.size for m in chosen))}'
                                    f'　（共 {len(self.found):,} 個模型 {pretty(total)}{extra}）')
        self.delete_button.state(['!disabled'] if chosen and not self.busy else ['disabled'])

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
            text += f'\n同名同大小的另一份：{model.duplicate_of}（保留那一份，這份可以刪）'
        self.detail.configure(text=text)

    def reveal(self):
        model = self.found.get(self.tree.focus())
        if not model:
            return
        try:
            if os.path.isdir(model.path):
                os.startfile(model.path)
            else:
                subprocess.Popen(['explorer.exe', f'/select,{model.path}'])
        except OSError as error:
            messagebox.showerror('無法開啟', str(error), parent=self.root)

    def delete(self):
        chosen = [(iid, self.found[iid]) for iid in self.checked if iid in self.found]
        if not chosen or self.busy:
            return
        total = sum(model.size for _, model in chosen)
        lines = [f'{pretty(model.size):>10}  {model.source:<12} {model.name}' for _, model in chosen]
        warning = ('Ollama 模型會用 ollama rm 移除；其他會移到資源回收筒，可以復原，清空回收筒後才會釋出空間。'
                   '請先關閉正在使用這些模型的程式。')
        if not confirm(self.root, self.px, '確認移除模型', f'移除 {len(chosen):,} 個模型 · {pretty(total)}',
                       lines, warning, '移除'):
            return
        hwnd = int(self.root.wm_frame(), 0)

        def task():
            errors, freed = [], 0
            for index, (iid, model) in enumerate(chosen):
                if self.cancel.is_set():
                    break
                self.events.put(('status', f'正在移除 {index + 1}/{len(chosen)} · {model.name}'))
                try:
                    if model.remove == 'ollama':
                        aimodels.remove_ollama(model)
                    else:
                        windows.recycle(model.path, hwnd)
                    freed += model.size
                    self.events.put(('removed', (iid, True)))
                except OSError as error:
                    errors.append(f'{model.name}\n{error}')
                    self.events.put(('removed', (iid, False)))
            self.events.put(('report', (freed, errors)))

        if self.run(task):
            self.delete_button.state(['disabled'])
