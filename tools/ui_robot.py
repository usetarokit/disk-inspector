"""Click through the real app in a sandbox, the way a person would, and check what happens.

    py -3.12 tools/ui_robot.py            # all scenarios
    py -3.12 tools/ui_robot.py quick      # only scenarios whose name contains "quick"

Everything the app reads or writes lives in a temporary folder: LOCALAPPDATA points there, Quick Clean's
catalog is cut down to two folders inside it, the Projects page searches a folder inside it, and the AI,
Games and disk-scan searches are replaced so nothing on this PC is read, deleted or sent anywhere.
Buttons are pressed with real mouse events (enter, press, release), so a disabled or hidden button
does nothing here either; dialogs are answered by finding their window and pressing their button.
"""
import dataclasses
import faulthandler
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SANDBOX = Path(tempfile.mkdtemp(prefix='disk_inspector_ui_'))
os.environ['LOCALAPPDATA'] = str(SANDBOX / 'AppData')  # before the app's modules work out their data folder
sys.path.insert(0, str(REPO))
sys.dont_write_bytecode = True

import tkinter as tk  # noqa: E402
from tkinter import messagebox  # noqa: E402

import aimodels  # noqa: E402
import cleaners  # noqa: E402
import devpages  # noqa: E402
import engine  # noqa: E402
import games  # noqa: E402
import updates  # noqa: E402
import windows  # noqa: E402
import app as disk_app  # noqa: E402
from i18n import t  # noqa: E402

DATA = devpages.DATA
assert str(DATA).startswith(str(SANDBOX)), DATA
TIMEOUT = 90  # seconds; creating a window can be very slow on a busy PC


# ---- sandbox ----

def fill(folder, files=3, size=64 * 1024):
    folder.mkdir(parents=True, exist_ok=True)
    for index in range(files):
        (folder / f'file{index}.bin').write_bytes(b'x' * size)


def node_project(folder):
    fill(folder / 'node_modules' / 'left-pad')
    (folder / 'package.json').write_text('{"name": "demo"}', encoding='utf-8')


SAFE_DIR, COST_DIR = SANDBOX / 'cache-safe', SANDBOX / 'cache-cost'
PROJECTS_DIR = SANDBOX / 'projects'
SAFE_TARGET = dataclasses.replace(cleaners.BY_KEY['user_temp'], paths=(str(SAFE_DIR),), min_age_days=0)
COST_TARGET = dataclasses.replace(cleaners.BY_KEY['maven'], paths=(str(COST_DIR),))
cleaners.CATALOG = (SAFE_TARGET, COST_TARGET)
cleaners.BY_KEY = {target.key: target for target in cleaners.CATALOG}

updates.due = lambda now=None: False  # never contact the update server
aimodels.find = lambda drives, cancel, emit, progress, image_roots=None: None
games.find = lambda drives, cancel, emit, progress: None

scan_gate = threading.Event()


def held_scan(connection, roots, cancel, report, excluded, fast=True, stage=None):
    """A disk scan that runs until it is stopped, so scenarios can act while one is in progress."""
    scan_gate.set()
    while not cancel.is_set():
        time.sleep(0.05)
    return 0, 0, 0


engine.scan = held_scan


# ---- what the user would see ----

class Dialogs:
    """Stands in for the native message boxes, which would otherwise block the robot."""

    def __init__(self):
        self.shown = []
        self.answers = {}
        for name, default in (('showinfo', 'ok'), ('showwarning', 'ok'), ('showerror', 'ok'),
                              ('askyesno', False), ('askokcancel', False), ('askyesnocancel', None)):
            setattr(messagebox, name, self.recorder(name, default))

    def recorder(self, kind, default):
        def show(title=None, message=None, **options):
            self.shown.append((kind, title, message))
            return self.answers.get(kind, default)
        return show

    def take(self):
        shown, self.shown = self.shown, []
        return shown


class Robot:
    def __init__(self):
        self.errors = []
        self.dialogs = Dialogs()
        windows.enable_dpi_awareness()
        self.root = tk.Tk()
        self.root.report_callback_exception = lambda *info: self.errors.append(''.join(traceback.format_exception(*info)))
        self.root.geometry('1500x950+0+0')
        # Mapped (so layout, clicks and dialogs behave as on screen) but invisible, so it is never in the way.
        self.root.attributes('-alpha', 0.0)
        self.root.title('Disk Inspector UI robot')
        DATA.mkdir(parents=True, exist_ok=True)
        node_project(PROJECTS_DIR / 'web-app')
        # A package manager's store looks like projects (package.json + node_modules) but must never be listed.
        node_project(PROJECTS_DIR / '.bun' / 'install' / 'cache' / 'protobufjs@6.8.8@@@1' / 'cli')
        devpages.save_settings(project_roots=[str(PROJECTS_DIR)])
        self.app = disk_app.App(self.root, DATA)
        self.pump(0.5)

    def pump(self, seconds=0.1):
        end = time.monotonic() + seconds
        while True:
            self.root.update()
            if time.monotonic() >= end:
                return
            time.sleep(0.02)

    def wait(self, condition, what, timeout=TIMEOUT):
        log(f'wait for {what}')
        end = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > end:
                raise AssertionError(f'timed out waiting for {what}')
            self.pump(0.05)
        self.pump(0.05)

    def idle(self):
        self.wait(lambda: not self.app.job and not any(page.busy for page in self.app.pages.values()),
                  'all work to finish')

    def click(self, widget):
        """Press and release the left button over the middle of a widget, like a mouse."""
        self.wait(widget.winfo_viewable, f'{describe(widget)} to be on screen')
        log(f'click {describe(widget)}')
        x, y = widget.winfo_width() // 2, widget.winfo_height() // 2
        widget.event_generate('<Enter>', x=x, y=y)
        widget.event_generate('<ButtonPress-1>', x=x, y=y)
        widget.event_generate('<ButtonRelease-1>', x=x, y=y)
        if widget.winfo_exists():  # a Close or OK button takes its window with it
            widget.event_generate('<Leave>', x=x, y=y)
        self.pump(0.1)

    def click_canvas_item(self, canvas, item):
        x0, y0, x1, y1 = canvas.bbox(item)
        x, y = (x0 + x1) // 2, (y0 + y1) // 2
        canvas.event_generate('<Motion>', x=x, y=y)
        canvas.event_generate('<Button-1>', x=x, y=y)
        canvas.event_generate('<ButtonRelease-1>', x=x, y=y)
        self.pump(0.1)

    def click_tree_row(self, tree, iid):
        """Click the first column of a row, where the pages draw their tick box."""
        tree.see(iid)
        self.pump(0.05)
        x, y, width, height = tree.bbox(iid, '#0')
        tree.event_generate('<Button-1>', x=x + width // 2, y=y + height // 2)
        self.pump(0.05)

    def report_text(self, window):
        """Everything a cleanup report window says, labels and list together."""
        parts = [text_of(w) for w in walk(window) if isinstance(w, tk.Widget) and text_of(w)]
        parts += [w.get('1.0', 'end') for w in walk(window) if isinstance(w, tk.Text)]
        return '\n'.join(parts)

    def nav(self, page):
        self.click(self.app.nav[page])
        self.wait(lambda: self.app.active_page == page, f'the {page} page to open')

    def button(self, parent, text):
        found = [widget for widget in walk(parent) if text_of(widget) == text and widget.winfo_viewable()]
        if len(found) != 1:
            raise AssertionError(f'expected one visible button "{text}", found {len(found)}')
        return found[0]

    def dialog(self, title):
        def find():
            return next((w for w in self.root.winfo_children()
                         if isinstance(w, tk.Toplevel) and w.winfo_exists() and w.title() == title), None)
        self.wait(lambda: find() is not None, f'the "{title}" window')
        return find()

    def answer(self, title, button_text):
        """Press a button in a window that is (or soon will be) open, from inside its modal wait."""
        deadline = time.monotonic() + TIMEOUT

        def press():
            window = next((w for w in self.root.winfo_children()
                           if isinstance(w, tk.Toplevel) and w.winfo_exists() and w.title() == title), None)
            log(f'looking for "{title}": {"found" if window else "not yet"}'
                f'{"" if window is None else f", viewable={window.winfo_viewable()}"}; open windows: '
                f'{[w.title() for w in self.root.winfo_children() if isinstance(w, tk.Toplevel)]}')
            ready = window is not None and window.winfo_viewable() and any(
                text_of(w) == button_text and w.winfo_viewable() for w in walk(window))
            if not ready and time.monotonic() < deadline:  # the window maps before its buttons do
                self.root.after(50, press)
                return
            try:
                self.click(self.button(window, button_text))
            except Exception:
                log(traceback.format_exc())
                self.errors.append(traceback.format_exc())
                window.destroy()  # never leave a modal window waiting for a click that will not come
        self.root.after(50, press)

    def close(self):
        self.app.close()
        self.pump(0.3)
        try:
            self.root.destroy()
        except tk.TclError:
            pass


STARTED = time.monotonic()


def log(message):
    if os.environ.get('UI_ROBOT_VERBOSE'):
        print(f'    {time.monotonic() - STARTED:7.1f}s  {message}', flush=True)


def walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from walk(child)


def text_of(widget):
    try:
        return widget.cget('text')
    except tk.TclError:
        return None


def describe(widget):
    return f'"{text_of(widget)}"' if text_of(widget) else str(widget)


def clickable_items(canvas):
    return [item for item in canvas.find_all() if canvas.tag_bind(item, '<Button-1>')]


# ---- scenarios ----

def scenario_dashboard_starts_empty_without_scanning(robot):
    dashboard = robot.app.pages['dashboard']
    assert robot.app.active_page == 'dashboard'
    assert dashboard.layout and dashboard.layout[0], 'a brand-new install should show the welcome card'
    assert not robot.app.job and not any(page.busy for page in robot.app.pages.values()), 'opening started work'


def scenario_refresh_all_fills_every_page(robot):
    dashboard = robot.app.pages['dashboard']
    robot.click(dashboard.refresh_button)
    robot.wait(lambda: dashboard.refresh_step is None and not any(p.busy for p in robot.app.pages.values()),
               'Refresh All to finish')
    for name in ('quick', 'projects', 'aimodels', 'games'):
        assert (DATA / f'{name}.json').is_file(), f'{name} result was not saved'
    robot.nav('dashboard')
    assert not dashboard.layout[0], 'the welcome card stayed after Refresh All'


def scenario_dashboard_tiles_open_their_pages(robot):
    dashboard = robot.app.pages['dashboard']
    reached = set()
    canvases = [w for w in walk(dashboard.body) if isinstance(w, tk.Canvas)]
    for canvas in canvases:
        for index in range(len(clickable_items(canvas))):
            robot.nav('dashboard')
            item = clickable_items(canvas)[index]
            robot.click_canvas_item(canvas, item)
            assert robot.app.active_page != 'dashboard', 'a dashboard tile did nothing'
            reached.add(robot.app.active_page)
    robot.nav('dashboard')
    assert {'quick', 'projects'} <= reached, f'tiles only reached {sorted(reached)}'


def scenario_quick_clean_deletes_only_what_was_confirmed(robot):
    fill(SAFE_DIR)
    fill(COST_DIR)
    robot.nav('quick')
    page = robot.app.pages['quick']
    robot.click(robot.button(page.frame, t('quick.btn_recalc')))
    robot.idle()
    assert page.checked == {SAFE_TARGET.key}, f'expected only the green item ticked, got {page.checked}'
    robot.answer(t('quick.confirm_title'), t('quick.confirm_action'))
    robot.click(page.clean_button)
    report = robot.dialog(t('quick.report_title'))
    robot.idle()
    assert not any(SAFE_DIR.iterdir()), 'the confirmed cache was not emptied'
    assert SAFE_DIR.is_dir(), 'the cache folder itself should stay'
    assert len(list(COST_DIR.iterdir())) == 3, 'an unticked item was touched'
    assert (DATA / 'last-cleanup.json').is_file(), 'the cleanup was not recorded'
    assert says_duration(robot.report_text(report)), 'the report does not say how long the cleanup took'
    robot.click(robot.button(report, t('btn.close')))


def scenario_quick_clean_cancel_deletes_nothing(robot):
    fill(SAFE_DIR)
    page = robot.app.pages['quick']
    robot.nav('quick')
    robot.click(robot.button(page.frame, t('quick.btn_recalc')))
    robot.idle()
    robot.answer(t('quick.confirm_title'), t('btn.cancel'))
    robot.click(page.clean_button)
    robot.wait(lambda: not any(isinstance(w, tk.Toplevel) and w.title() == t('quick.confirm_title')
                               for w in robot.root.winfo_children()), 'the confirmation to close')
    robot.idle()
    assert len(list(SAFE_DIR.iterdir())) == 3, 'Cancel still deleted files'


def scenario_quick_clean_explains_a_running_scan(robot):
    fill(SAFE_DIR)
    page = robot.app.pages['quick']
    robot.nav('quick')
    robot.click(robot.button(page.frame, t('quick.btn_recalc')))
    robot.idle()
    robot.nav('overview')
    scan_gate.clear()
    robot.click(robot.app.scan_button)
    robot.wait(scan_gate.is_set, 'the scan to start')
    robot.nav('quick')
    robot.dialogs.take()
    robot.click(page.clean_button)
    shown = robot.dialogs.take()
    assert shown == [('showinfo', t('quick.busy_title'), t('cleanup.busy_scan'))], f'got {shown}'
    assert len(list(SAFE_DIR.iterdir())) == 3, 'files were deleted during a scan'
    robot.nav('overview')
    robot.click(robot.app.stop_button)
    robot.idle()


def search_projects(robot):
    robot.nav('projects')
    page = robot.app.pages['projects']
    robot.click(page.find_button)
    robot.idle()
    return page


def tick_project(robot, page, path):
    iid = next(iid for iid, item in page.found.items() if os.path.normcase(item.path) == os.path.normcase(path))
    robot.click_tree_row(page.tree, iid)
    assert item_checked(page, path), f'clicking the row did not tick {path}'


def item_checked(page, path):
    return any(os.path.normcase(p) == os.path.normcase(path) for p in page.checked)


def says_duration(text):
    before, after = t('cleanup.took', elapsed='\0').split('\0')
    return re.search(re.escape(before) + r'\d+:\d\d' + re.escape(after), text) is not None


def scenario_projects_never_lists_a_package_manager_store(robot):
    page = search_projects(robot)
    paths = [item.path for item in page.found.values()]
    assert any(path.endswith(os.path.join('web-app', 'node_modules')) for path in paths), f'found {paths}'
    assert not any('.bun' in path for path in paths), f'the bun cache was listed: {paths}'


def scenario_projects_delete_ends_with_a_summary(robot):
    node_project(PROJECTS_DIR / 'web-app')
    page = search_projects(robot)
    target = PROJECTS_DIR / 'web-app' / 'node_modules'
    tick_project(robot, page, target)
    robot.dialogs.take()
    robot.answer(t('projects.confirm_title'), t('projects.confirm_action'))
    robot.click(page.delete_button)
    report = robot.dialog(t('quick.report_title'))
    robot.idle()
    text = robot.report_text(report)
    assert not target.exists(), 'the confirmed node_modules is still there'
    assert (PROJECTS_DIR / 'web-app' / 'package.json').is_file(), 'the project itself was touched'
    assert says_duration(text), f'no duration in the report:\n{text}'
    assert str(target) in text, f'the report does not list what was deleted:\n{text}'
    assert not any(t('cleanup.report_not_done', count=n) in text for n in range(1, 20)), \
        f'a clean run reported problems:\n{text}'
    assert robot.dialogs.take() == [], 'a separate message box popped up'
    robot.click(robot.button(report, t('btn.close')))


def scenario_projects_vanished_folder_is_explained_in_the_summary(robot):
    node_project(PROJECTS_DIR / 'web-app')
    node_project(PROJECTS_DIR / 'old-app')
    page = search_projects(robot)
    kept, vanished = PROJECTS_DIR / 'web-app' / 'node_modules', PROJECTS_DIR / 'old-app' / 'node_modules'
    tick_project(robot, page, kept)
    tick_project(robot, page, vanished)
    shutil.rmtree(vanished)  # something else removes it between the search and the delete
    robot.dialogs.take()
    robot.answer(t('projects.confirm_title'), t('projects.confirm_action'))
    robot.click(page.delete_button)
    report = robot.dialog(t('quick.report_title'))
    robot.idle()
    text = robot.report_text(report)
    assert not kept.exists(), 'the folder that was still there was not deleted'
    assert t('cleanup.report_not_done', count=1) in text, f'the problem is not summarised:\n{text}'
    assert t('projects.err_gone', path=str(vanished)) in text, f'the reason is missing:\n{text}'
    assert robot.dialogs.take() == [], 'the problem was shown in a separate message box instead of the summary'
    robot.click(robot.button(report, t('btn.close')))


def scenario_every_page_opens(robot):
    for _, keys in disk_app.navigation():
        for key in keys:
            robot.nav(key)
            robot.idle()
    robot.nav('dashboard')


SCENARIOS = [value for name, value in globals().items() if name.startswith('scenario_')]


def main(argv):
    chosen = [s for s in SCENARIOS if not argv or any(word in s.__name__ for word in argv)]
    robot = Robot()
    failures = 0
    try:
        for scenario in chosen:
            name = scenario.__name__.removeprefix('scenario_')
            started = time.monotonic()
            robot.errors.clear()
            # A scenario stuck inside a modal wait never reaches its own timeout: dump every thread and exit.
            faulthandler.dump_traceback_later(TIMEOUT * 2, exit=True)
            try:
                scenario(robot)
                faulthandler.cancel_dump_traceback_later()
                unexpected = [d for d in robot.dialogs.take() if d[0] == 'showerror']
                if robot.errors or unexpected:
                    raise AssertionError('\n'.join(robot.errors) or f'error dialog: {unexpected}')
                print(f'PASS  {name}  ({time.monotonic() - started:.1f} s)', flush=True)
            except Exception:
                failures += 1
                print(f'FAIL  {name}\n{traceback.format_exc()}', flush=True)
    finally:
        robot.close()
        shutil.rmtree(SANDBOX, ignore_errors=True)
    print(f'{len(chosen) - failures}/{len(chosen)} scenarios passed')
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
