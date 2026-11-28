"""Visual PC game library page with per-game storage charts and drive-move guides."""

import os
import subprocess
import time
import tkinter as tk
from tkinter import messagebox, ttk

import charts
import games
import gametitles
from devpages import BG, INK, LINE, MUTED, PANEL, Page, load_cache, pretty, save_cache, stamp, ui_font
from i18n import t


# Each launcher keeps one recognisable colour in the platform view.
PLATFORM_COLORS = {
    'steam': '#2a6fb0',
    'hoyoplay': '#8957cc',
    'epic': '#d4700f',
    'xbox': '#2f8f3a',
    'riot': '#d24c4a',
    'gog': '#a8457a',
    'ea': '#4a5d7e',
    'ubisoft': '#0f8b8a',
    'battlenet': '#1f9bc4',
    'standalone': '#a9810f',
}
TREEMAP_MAX = 24  # games drawn as their own tile; the rest share one "other" tile


def _platform_color(code):
    return PLATFORM_COLORS.get(code, charts.PALETTE[-1])


class GameLibrary(Page):
    def __init__(self, parent, app):
        self.COLUMNS = (
            ('#0', t('games.col_name'), 260, 'w'),
            ('platform', t('games.col_platform'), 110, 'w'),
            ('drive', t('games.col_drive'), 65, 'center'),
            ('size', t('games.col_size'), 100, 'e'),
            ('mtime', t('games.col_mtime'), 100, 'e'),
            ('path', t('games.col_path'), 380, 'w'),
        )
        super().__init__(parent, app, t('games.title'), t('games.subtitle'))
        self.found = {}
        self.sort = ('size', True)
        self.loaded = False

        self.find_button = ttk.Button(self.actions, text=t('games.btn_rescan'), style='Primary.TButton', command=self.start)
        self.find_button.pack(side='right')
        self.lookup_button = ttk.Button(self.actions, text=t('games.btn_lookup_names'), command=self.lookup_names)
        self.lookup_button.pack(side='right', padx=(0, 6))

        controls = tk.Frame(self.frame, bg=BG)
        controls.pack(fill='x', pady=(0, 6))

        self._chart_modes = [
            ('treemap', t('games.chart_mode_treemap')),
            ('games', t('games.chart_mode_games')),
            ('platform', t('games.chart_mode_platform')),
            ('drive', t('games.chart_mode_drive')),
        ]
        self._label_to_chart = {lbl: code for code, lbl in self._chart_modes}
        ttk.Label(controls, text=t('games.label_chart')).pack(side='left', padx=(0, 4))
        self.chart_mode = tk.StringVar(value=t('games.chart_mode_treemap'))
        chart_combo = ttk.Combobox(
            controls, textvariable=self.chart_mode, state='readonly', width=18,
            values=[lbl for _, lbl in self._chart_modes],
        )
        chart_combo.pack(side='left')
        chart_combo.bind('<<ComboboxSelected>>', lambda _: self.update_chart())

        self._platform_options = [('all', t('games.filter_all_platforms'))] + [
            (code, games.platform_label(code)) for code in games.PLATFORMS
        ]
        self._label_to_platform = {lbl: code for code, lbl in self._platform_options}
        self.platform_filter = tk.StringVar(value=t('games.filter_all_platforms'))
        self.platform_combo = ttk.Combobox(
            controls, textvariable=self.platform_filter, state='readonly', width=14,
            values=[lbl for _, lbl in self._platform_options],
        )
        self.platform_combo.pack(side='right')
        self.platform_combo.bind('<<ComboboxSelected>>', lambda _: self.resort())
        ttk.Label(controls, text=t('games.label_platform')).pack(side='right', padx=(10, 4))

        self._drive_options = [('all', t('games.filter_all_drives'))]
        self._label_to_drive = {t('games.filter_all_drives'): 'all'}
        self.drive_filter = tk.StringVar(value=t('games.filter_all_drives'))
        self.drive_combo = ttk.Combobox(
            controls, textvariable=self.drive_filter, state='readonly', width=10,
            values=[t('games.filter_all_drives')],
        )
        self.drive_combo.pack(side='right')
        self.drive_combo.bind('<<ComboboxSelected>>', lambda _: self.resort())
        ttk.Label(controls, text=t('games.label_drive')).pack(side='right', padx=(0, 4))

        self.chart = charts.ChartCanvas(self.frame, height=120)
        self.chart.pack(fill='x', pady=(0, 6))

        bottom = self.footer()
        row = ttk.Frame(bottom)
        row.pack(fill='x', before=self.progress, pady=(6, 0))
        self.summary = tk.Label(row, bg=BG, fg=INK, font=(ui_font(), 10, 'bold'), anchor='w')
        self.summary.pack(side='left')
        ttk.Button(row, text=t('games.btn_guide'), style='Primary.TButton', command=self.open_guide).pack(side='right')
        self.settings_button = ttk.Button(row, text=t('games.btn_open_settings'), command=self.open_platform_settings)
        self.settings_button.pack(side='right', padx=(0, 6))
        self.reveal_button = ttk.Button(row, text=t('btn.open_explorer'), command=self.reveal)
        self.reveal_button.pack(side='right', padx=(0, 6))
        self.uninstall_button = ttk.Button(row, text=t('games.btn_uninstall'), command=self.uninstall)
        self.uninstall_button.pack(side='right', padx=(0, 6))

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
        self.tree.bind('<<TreeviewSelect>>', lambda _: self.describe())
        self.tree.bind('<Double-1>', lambda _: self.reveal())

        when, data = load_cache('games')
        if data:
            self.loaded = True
            for values in data:
                try:
                    self.add(games.Game(**values))
                except TypeError:
                    continue
            self.refresh_drive_options()
            self.resort()
            self.status.set(t('games.cached_status', when=stamp(when)))
        self.update_summary()
        self.describe()

    def ensure(self):
        if not self.loaded and not self.busy:
            self.loaded = True
            self.start()

    def start(self):
        drives = [path for path, fixed in self.app.drive_list if fixed]
        self.found.clear()
        self.tree.delete(*self.tree.get_children())
        collected = []

        def emit(game):
            collected.append(game)
            self.events.put(('found', game))

        def task():
            games.find(drives, self.cancel, emit, lambda text: self.events.put(('status', text)))
            save_cache('games', [game.to_json() for game in collected])
            total = sum(game.size for game in collected)
            self.events.put(('status', t('games.found_status', count=len(collected), size=pretty(total), when=stamp(time.time()))))

        if self.run(task):
            self.find_button.state(['disabled'])
            self.lookup_button.state(['disabled'])
            self.describe()

    def lookup_names(self):
        """Fetch missing names online. This is the only place the page goes online, and only on request."""
        if self.busy:
            return
        found = list(self.found.values())
        count = len(gametitles.pending(found))
        if not count:
            self.status.set(t('games.lookup_none'))
            return
        if not messagebox.askyesno(t('games.lookup_title'), t('games.lookup_msg', count=count), parent=self.root):
            return

        def task():
            got, missing, error = gametitles.lookup(
                found, self.cancel,
                lambda current, total: self.events.put(
                    ('status', t('games.lookup_progress', current=current, total=total))),
            )
            if error == 'limited':
                text = t('games.lookup_limited', found=got)
            elif error:
                text = t('games.lookup_network', found=got)
            else:
                text = t('games.lookup_done', found=got, missing=missing)
            self.events.put(('status', text))

        if self.run(task):
            self.find_button.state(['disabled'])
            self.lookup_button.state(['disabled'])

    def _refresh_lookup_button(self):
        if self.busy:
            return
        count = len(gametitles.pending(list(self.found.values())))
        if count > 0:
            self.lookup_button.configure(text=f"{t('games.btn_lookup_names')} ({count})")
            self.lookup_button.state(['!disabled'])
        else:
            self.lookup_button.configure(text=t('games.btn_lookup_names'))
            self.lookup_button.state(['disabled'])

    def finished(self):
        super().finished()
        self.find_button.state(['!disabled'])
        self.refresh_drive_options()
        self.resort()
        self.describe()
        self._refresh_lookup_button()

    def handle(self, event, value):
        if event == 'status':
            self.status.set(value)
        elif event == 'found':
            self.add(value)
            if len(self.found) % 10 == 0:
                self.update_summary()

    def add(self, game):
        iid = self.tree.insert('', 'end', text='')
        self.found[iid] = game
        self.render(iid)

    def render(self, iid):
        game = self.found[iid]
        self.tree.item(
            iid,
            text=gametitles.display_name(game),
            values=(
                games.platform_label(game.platform),
                game.drive,
                pretty(game.size),
                time.strftime('%Y-%m-%d', time.localtime(game.mtime)) if game.mtime else '',
                game.path,
            ),
        )

    def refresh_drive_options(self):
        drives = sorted({game.drive for game in self.found.values() if game.drive})
        options = [('all', t('games.filter_all_drives'))] + [(d, d) for d in drives]
        self._drive_options = options
        self._label_to_drive = {lbl: code for code, lbl in options}
        self.drive_combo.configure(values=[lbl for _, lbl in options])
        if self.drive_filter.get() not in self._label_to_drive:
            self.drive_filter.set(t('games.filter_all_drives'))

    def filtered_items(self):
        p_choice = self._label_to_platform.get(self.platform_filter.get(), 'all')
        d_choice = self._label_to_drive.get(self.drive_filter.get(), 'all')
        return [
            (iid, game)
            for iid, game in self.found.items()
            if (p_choice == 'all' or game.platform == p_choice) and (d_choice == 'all' or game.drive == d_choice)
        ]

    def resort(self):
        key, descending = self.sort
        fields = {
            '#0': lambda g: gametitles.display_name(g).lower(),
            'platform': lambda g: games.platform_label(g.platform).lower(),
            'drive': lambda g: g.drive,
            'size': lambda g: g.size,
            'mtime': lambda g: g.mtime,
            'path': lambda g: g.path.lower(),
        }
        p_choice = self._label_to_platform.get(self.platform_filter.get(), 'all')
        d_choice = self._label_to_drive.get(self.drive_filter.get(), 'all')
        visible = []
        for iid, game in self.found.items():
            if (p_choice == 'all' or game.platform == p_choice) and (d_choice == 'all' or game.drive == d_choice):
                visible.append(iid)
            else:
                self.tree.detach(iid)
        for index, iid in enumerate(sorted(visible, key=lambda item: fields[key](self.found[item]), reverse=descending)):
            self.tree.move(iid, '', index)
            self.render(iid)
        self.update_summary()

    def sort_by(self, key):
        self.sort = (key, not self.sort[1] if self.sort[0] == key else key in ('size', 'mtime'))
        self.resort()

    def update_summary(self):
        items = self.filtered_items()
        total = sum(game.size for _, game in items)
        c_size = sum(game.size for _, game in items if game.drive.upper() == 'C:\\')
        extra = t('games.summary_c', size=pretty(c_size)) if c_size else ''
        self.summary.configure(text=t('games.summary', count=len(items), total=pretty(total), extra=extra))
        self._refresh_lookup_button()
        self.update_chart()

    def update_chart(self):
        mode = self._label_to_chart.get(self.chart_mode.get(), 'treemap')
        items = self.filtered_items()
        total = sum(game.size for _, game in items)

        if mode == 'treemap':
            ranked = sorted(items, key=lambda pair: pair[1].size, reverse=True)
            tiles = []
            for idx, (iid, game) in enumerate(ranked[:TREEMAP_MAX]):
                pct = (game.size / total * 100.0) if total else 0.0
                name = gametitles.display_name(game)
                tiles.append({
                    'key': iid,
                    'label': name,
                    'value': game.size,
                    'subtitle': f'{pretty(game.size)} · {pct:.1f}%',
                    'caption': f'{games.platform_label(game.platform)} · {game.drive}',
                    'color': charts.PALETTE[idx % len(charts.PALETTE)],
                    'tooltip': t('games.chart_game_tip', name=name, platform=games.platform_label(game.platform),
                                 drive=game.drive, size=pretty(game.size), pct=pct),
                })
            rest = ranked[TREEMAP_MAX:]
            if rest:
                rest_size = sum(game.size for _, game in rest)
                label = t('games.treemap_other', count=len(rest))
                tiles.append({
                    'key': None,
                    'label': label,
                    'value': rest_size,
                    'subtitle': pretty(rest_size),
                    'color': '#9a90a6',
                    'tooltip': t('games.chart_group_tip', label=label, size=pretty(rest_size), count=len(rest),
                                 pct=(rest_size / total * 100.0) if total else 0.0),
                })
            compact = getattr(self.app, 'short_window', False)
            self.chart.set_treemap(
                t('games.chart_treemap_title'),
                tiles,
                right_text=t('chart.total_tag', total=pretty(total)) if total else '',
                height=170 if compact else 250,
                on_click=self.focus_game,
                empty_text=t('games.chart_empty'),
            )
            return

        if mode == 'games':
            ranked = sorted(items, key=lambda pair: pair[1].size, reverse=True)[:8]
            bar_items = []
            for idx, (iid, game) in enumerate(ranked):
                pct = (game.size / total * 100.0) if total else 0.0
                bar_items.append({
                    'key': iid,
                    'label': gametitles.display_name(game),
                    'value': game.size,
                    'value_text': f'{pretty(game.size)} ({pct:.1f}%)',
                    'color': charts.PALETTE[idx % len(charts.PALETTE)],
                    'tooltip': t(
                        'games.chart_game_tip',
                        name=gametitles.display_name(game),
                        platform=games.platform_label(game.platform),
                        drive=game.drive,
                        size=pretty(game.size),
                        pct=pct,
                    ),
                })
            self.chart.set_bars(
                t('games.chart_games_title'),
                bar_items,
                right_text=t('chart.total_tag', total=pretty(total)) if total else '',
                max_items=8,
                on_click=self.focus_game,
                empty_text=t('games.chart_empty'),
                compact=True,
            )
            return

        if mode == 'platform':
            d_choice = self._label_to_drive.get(self.drive_filter.get(), 'all')
            scope_items = [(iid, g) for iid, g in self.found.items() if d_choice == 'all' or g.drive == d_choice]
            scope_total = sum(g.size for _, g in scope_items)
            buckets = {}
            for _, g in scope_items:
                prev_sz, prev_cnt = buckets.get(g.platform, (0, 0))
                buckets[g.platform] = (prev_sz + g.size, prev_cnt + 1)
            ordered = sorted(buckets.items(), key=lambda kv: kv[1][0], reverse=True)
            current = self._label_to_platform.get(self.platform_filter.get(), 'all')
            segments = [
                {
                    'key': code,
                    'label': f'{games.platform_label(code)} ({pretty(sz)})',
                    'value': sz,
                    'color': _platform_color(code),
                    'active': current == code,
                    'tooltip': t(
                        'games.chart_group_tip',
                        label=games.platform_label(code),
                        size=pretty(sz),
                        count=cnt,
                        pct=(sz / scope_total * 100.0) if scope_total else 0.0,
                    ),
                }
                for code, (sz, cnt) in ordered
            ]
            self.chart.set_stacked(
                t('games.chart_platform_title'),
                segments,
                total=scope_total,
                right_text=t('chart.total_tag', total=pretty(scope_total)) if scope_total else '',
                height=76,
                on_click=self.on_platform_click,
                empty_text=t('games.chart_empty'),
            )
            return

        p_choice = self._label_to_platform.get(self.platform_filter.get(), 'all')
        scope_items = [(iid, g) for iid, g in self.found.items() if p_choice == 'all' or g.platform == p_choice]
        scope_total = sum(g.size for _, g in scope_items)
        buckets = {}
        for _, g in scope_items:
            prev_sz, prev_cnt = buckets.get(g.drive, (0, 0))
            buckets[g.drive] = (prev_sz + g.size, prev_cnt + 1)
        ordered = sorted(buckets.items(), key=lambda kv: kv[1][0], reverse=True)
        current = self._label_to_drive.get(self.drive_filter.get(), 'all')
        segments = [
            {
                'key': drive,
                'label': f'{drive} ({pretty(sz)})',
                'value': sz,
                'color': charts.PALETTE[idx % len(charts.PALETTE)],
                'active': current == drive,
                'tooltip': t(
                    'games.chart_group_tip',
                    label=drive,
                    size=pretty(sz),
                    count=cnt,
                    pct=(sz / scope_total * 100.0) if scope_total else 0.0,
                ),
            }
            for idx, (drive, (sz, cnt)) in enumerate(ordered)
        ]
        self.chart.set_stacked(
            t('games.chart_drive_title'),
            segments,
            total=scope_total,
            right_text=t('chart.total_tag', total=pretty(scope_total)) if scope_total else '',
            height=76,
            on_click=self.on_drive_click,
            empty_text=t('games.chart_empty'),
        )

    def focus_game(self, iid):
        if iid not in self.found:
            return
        if not self.tree.exists(iid):
            return
        try:
            self.tree.selection_set(iid)
            self.tree.focus(iid)
            self.tree.see(iid)
        except tk.TclError:
            pass
        self.describe()

    def on_platform_click(self, code):
        current = self._label_to_platform.get(self.platform_filter.get(), 'all')
        if current == code:
            self.platform_filter.set(t('games.filter_all_platforms'))
        else:
            self.platform_filter.set(games.platform_label(code))
        self.resort()

    def on_drive_click(self, drive):
        current = self._label_to_drive.get(self.drive_filter.get(), 'all')
        if current == drive:
            self.drive_filter.set(t('games.filter_all_drives'))
        else:
            self.drive_filter.set(drive)
        self.resort()

    def selected_game(self):
        return self.found.get(self.tree.focus())

    def describe(self):
        game = self.selected_game()
        has_sel = game is not None
        for btn in (self.settings_button, self.reveal_button, self.uninstall_button):
            btn.state(['!disabled'] if has_sel else ['disabled'])
        if not game:
            self.detail.configure(text='')
            return
        tip = games.move_tip(game.platform)
        self.detail.configure(
            text=t(
                'games.detail',
                name=gametitles.display_name(game),
                platform=games.platform_label(game.platform),
                drive=game.drive,
                size=pretty(game.size),
                tip=tip,
                path=game.path,
            )
        )

    def reveal(self):
        game = self.selected_game()
        if not game:
            return
        try:
            if os.path.isdir(game.path):
                os.startfile(game.path)
            else:
                subprocess.Popen(['explorer.exe', f'/select,{game.path}'])
        except OSError as error:
            messagebox.showerror(t('dialog.cannot_open'), str(error), parent=self.root)

    def _open_uri(self, uri, status_text):
        try:
            os.startfile(uri)
            self.status.set(status_text)
        except OSError as error:
            messagebox.showerror(t('dialog.cannot_open'), str(error), parent=self.root)

    def open_platform_settings(self):
        game = self.selected_game()
        if not game:
            return
        if game.platform == 'steam':
            self._open_uri('steam://open/settings', t('games.open_steam_status'))
            return
        launcher = str(game.launcher_path or '').strip()
        if launcher and ((os.path.isfile(launcher) and launcher.lower().endswith('.exe')) or os.path.isdir(launcher)):
            self._open_uri(
                launcher,
                t('games.open_launcher_status', platform=games.platform_label(game.platform)),
            )
            return
        self._open_uri('ms-settings:appsfeatures', t('games.open_win_apps_status', name=gametitles.display_name(game)))

    def uninstall(self):
        game = self.selected_game()
        if not game:
            return
        appid = str(game.appid or '').strip()
        if game.platform == 'steam' and appid.isdigit():
            if not messagebox.askyesno(
                t('games.uninstall_steam_title'),
                t('games.uninstall_steam_msg', name=gametitles.display_name(game), size=pretty(game.size)),
                parent=self.root,
            ):
                return
            self._open_uri(f'steam://uninstall/{appid}', t('games.uninstall_steam_status', name=gametitles.display_name(game)))
            return
        self._open_uri('ms-settings:appsfeatures', t('games.open_win_apps_status', name=gametitles.display_name(game)))

    def open_guide(self):
        dialog = tk.Toplevel(self.root)
        dialog.title(t('games.guide.title'))
        dialog.transient(self.root)
        dialog.geometry(f'{self.px(780)}x{self.px(540)}')
        dialog.minsize(self.px(560), self.px(400))

        panel = ttk.Frame(dialog, padding=self.px(16))
        panel.pack(fill='both', expand=True)

        # Pack bottom button bar first so HiDPI layouts never clip it.
        footer = ttk.Frame(panel)
        footer.pack(side='bottom', fill='x', pady=(10, 0))
        ttk.Button(footer, text=t('btn.close'), command=dialog.destroy).pack(side='right')
        ttk.Button(
            footer,
            text=t('games.guide.btn_steam_settings'),
            command=lambda: self._open_uri('steam://open/settings', t('games.open_steam_status')),
        ).pack(side='left')
        ttk.Button(
            footer,
            text=t('games.guide.btn_win_apps'),
            command=lambda: self._open_uri('ms-settings:appsfeatures', t('games.open_win_apps_generic')),
        ).pack(side='left', padx=(6, 0))
        game = self.selected_game()
        if game and os.path.isdir(game.path):
            ttk.Button(
                footer,
                text=t('games.guide.btn_open_game_dir'),
                command=self.reveal,
            ).pack(side='left', padx=(6, 0))

        ttk.Label(panel, text=t('games.guide.heading'), font=(ui_font(), 12, 'bold')).pack(anchor='w')
        ttk.Label(panel, text=t('games.guide.subtitle'), foreground=MUTED, wraplength=self.px(730)).pack(
            anchor='w', pady=(2, 10)
        )

        notebook = ttk.Notebook(panel)
        notebook.pack(fill='both', expand=True)

        tabs = (
            ('steam', 'games.guide.tab_steam', 'games.guide.body_steam'),
            ('hoyoplay', 'games.guide.tab_hoyoplay', 'games.guide.body_hoyoplay'),
            ('epic', 'games.guide.tab_epic', 'games.guide.body_epic'),
            ('xbox', 'games.guide.tab_xbox', 'games.guide.body_xbox'),
            ('riot', 'games.guide.tab_riot', 'games.guide.body_riot'),
            ('standalone', 'games.guide.tab_standalone', 'games.guide.body_standalone'),
            ('compress', 'games.guide.tab_compress', 'games.guide.body_compress'),
        )
        tab_frames = {}
        font = ui_font()
        for key, tab_key, body_key in tabs:
            frame = ttk.Frame(notebook, padding=self.px(10))
            notebook.add(frame, text=t(tab_key))
            txt = tk.Text(
                frame,
                wrap='word',
                font=(font, 9),
                bg=PANEL,
                fg=INK,
                highlightthickness=1,
                highlightbackground=LINE,
                bd=0,
                padx=12,
                pady=10,
            )
            bar = ttk.Scrollbar(frame, orient='vertical', command=txt.yview)
            txt.configure(yscrollcommand=bar.set)
            bar.pack(side='right', fill='y')
            txt.pack(fill='both', expand=True)
            txt.insert('1.0', t(body_key))
            txt.configure(state='disabled')
            tab_frames[key] = frame

        if game:
            target_tab = game.platform if game.platform in tab_frames else 'standalone'
            notebook.select(tab_frames[target_tab])

        dialog.bind('<Escape>', lambda _: dialog.destroy())
        dialog.grab_set()
