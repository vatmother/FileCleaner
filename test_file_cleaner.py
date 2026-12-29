"""実行: python -m unittest test_file_cleaner"""
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import file_cleaner as cleaner
import file_cleaner_gui as cleaner_gui

ALL = list(cleaner.CATEGORIES)


class CleanerTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="cleaner_test_")
        self.root = os.path.join(self.base, "対象 フォルダ")
        os.mkdir(self.root)
        self.addCleanup(shutil.rmtree, self.base, True)

    def make(self, rel, days=10, base=None):
        path = os.path.join(base or self.root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"12345")
        t = time.time() - days * 86400
        os.utime(path, (t, t))
        return path

    def found(self, categories=None, **kw):
        return {os.path.relpath(i.path, self.root).replace("\\", "/")
                for i in cleaner.scan(self.root, categories, **kw).items}

    def test_default_scan(self):
        for rel in ("a.py", "a.pyc", "only.pyc", "x.tmp", "new.TMP",
                    "~$book.xlsx", "Thumbs.db", "app.log", "memo.bak",
                    "pkg/__pycache__/m.pyc", ".git/x.tmp", "report.docx",
                    ".ipynb_checkpoints/n.ipynb"):
            self.make(rel, days=0 if rel == "new.TMP" else 10)
        self.assertEqual(self.found(), {
            "a.pyc", "x.tmp", "~$book.xlsx", "Thumbs.db", "pkg/__pycache__"})
        self.assertIn("new.TMP", self.found(min_age_days=0))
        self.assertTrue({"app.log", "memo.bak", ".ipynb_checkpoints"}
                        <= self.found(ALL))

    def test_empty_folders_report_topmost_only(self):
        os.makedirs(os.path.join(self.root, "e1", "e2"))
        os.makedirs(os.path.join(self.root, "used", "e3"))
        self.make("used/a.txt")
        self.assertEqual(self.found(["empty"], min_age_days=0), {"e1", "used/e3"})

    def test_junction_is_not_followed(self):
        outside = os.path.join(self.base, "outside")
        keep = self.make("keep.tmp", base=outside)
        self.make("__pycache__/m.pyc")
        for link in ("link", "__pycache__\\link"):
            subprocess.check_call(
                ["cmd", "/c", "mklink", "/J",
                 os.path.join(self.root, link), outside],
                stdout=subprocess.DEVNULL)
        items = cleaner.scan(self.root, ALL).items
        self.assertEqual([i.path for i in items],
                         [os.path.join(self.root, "__pycache__")])
        done, failed = cleaner.delete(items, self.root, permanent=True)
        self.assertEqual((len(done), failed), (1, []))
        self.assertTrue(os.path.exists(keep))

    def test_permanent_delete_only_removes_items(self):
        self.make("x.tmp")
        self.make("__pycache__/sub/m.pyc")
        keep = self.make("keep.txt")
        items = cleaner.scan(self.root).items
        done, failed = cleaner.delete(items, self.root, permanent=True)
        self.assertEqual((len(done), failed), (2, []))
        self.assertEqual(os.listdir(self.root), [os.path.basename(keep)])

    def test_changed_or_outside_items_are_kept(self):
        path = self.make("x.tmp")
        os.mkdir(os.path.join(self.root, "e"))
        items = cleaner.scan(self.root, ["temp", "empty"], 0).items
        with open(path, "ab") as f:
            f.write(b"new data")
        self.make("e/new.txt")
        outside = self.make("o.tmp", base=self.base)
        items.append(cleaner.Item(outside, "temp", False, 5,
                                  os.stat(outside).st_mtime))
        done, failed = cleaner.delete(items, self.root, permanent=True)
        self.assertEqual((done, len(failed)), ([], 3))
        self.assertTrue(os.path.exists(path) and os.path.exists(outside))

    def test_file_in_use_is_reported(self):
        path = self.make("x.tmp")
        items = cleaner.scan(self.root).items
        with open(path, "rb"):
            for permanent in (True, False):
                done, failed = cleaner.delete(items, self.root, permanent)
                self.assertEqual((len(done), len(failed)), (0, 1))
        self.assertTrue(os.path.exists(path))

    def location(self, name, category, targets=None, process=None):
        base = os.path.join(self.base, name)
        os.makedirs(base, exist_ok=True)
        return cleaner.Location(
            name, category, base,
            targets and [os.path.join(base, *t.split("/")) for t in targets],
            process)

    def test_system_temp_scan_and_delete(self):
        temp = self.location("Temp", "wintemp")
        self.make("old/a.dat", base=temp.base)
        self.make("busy/a.dat", base=temp.base)
        self.make("changed/a.dat", base=temp.base)
        self.make("mixed/a.dat", base=temp.base)
        self.make("mixed/new.dat", days=0, base=temp.base)
        self.make("old.txt", base=temp.base)
        # 作成日時は変えられないため、作成日時の判定は別のテストで確認する
        with mock.patch.object(cleaner, "system_locations", lambda: [temp]), \
                mock.patch.object(cleaner, "_touched", self.mtime_only):
            items = cleaner.scan_system(min_age_days=0).items
            self.assertEqual({os.path.basename(i.path) for i in items},
                             {"old", "busy", "changed", "old.txt"})
            self.make("changed/new.dat", days=0, base=temp.base)
            with open(os.path.join(temp.base, "busy", "a.dat"), "rb"):
                done, failed = cleaner.delete(items, None, permanent=True)
        self.assertEqual({os.path.basename(i.path) for i in done},
                         {"old", "old.txt"})
        self.assertEqual(set(os.listdir(temp.base)),
                         {"busy", "changed", "mixed"})
        self.assertEqual(os.listdir(os.path.join(temp.base, "busy")),
                         ["a.dat"])

    @staticmethod
    def mtime_only(st):
        # フォルダの更新日時は、中身を作った時点で新しくなるため除く
        return 0 if cleaner.stat.S_ISDIR(st.st_mode) else st.st_mtime

    def test_recently_created_old_file_is_kept(self):
        temp = self.location("Temp", "wintemp")
        self.make("just_extracted.txt", days=100, base=temp.base)
        with mock.patch.object(cleaner, "system_locations", lambda: [temp]):
            self.assertEqual(cleaner.scan_system().items, [])

    def test_browser_cache(self):
        loc = self.location("Chrome", "browser", ["Default/Cache"], "b.exe")
        cache = self.make("Default/Cache/data_0", base=loc.base)
        cookies = self.make("Default/Cookies", base=loc.base)
        with mock.patch.object(cleaner, "system_locations", lambda: [loc]):
            items = cleaner.scan_system().items
            self.assertEqual(len(items), 1)
            fake = items[0]._replace(path=cookies, is_dir=False)
            with mock.patch.object(cleaner, "_running_processes",
                                   lambda: {"b.exe"}):
                self.assertEqual(cleaner.running_browsers(items), ["Chrome"])
                self.assertEqual(cleaner.delete(items, None, True)[0], [])
            self.assertTrue(os.path.exists(cache))
            with mock.patch.object(cleaner, "_running_processes", set):
                done, failed = cleaner.delete(items + [fake], None, True)
        self.assertEqual((len(done), len(failed)), (1, 1))
        self.assertFalse(os.path.exists(cache))
        self.assertTrue(os.path.exists(cookies))

    def test_browser_discovery(self):
        data = os.path.join(self.base, "Google", "Chrome", "User Data")
        for rel in ("Default/Cache/f", "Default/Cookies", "Profile 1/Preferences",
                    "Profile 1/Code Cache/f", "Other/Cache/f"):
            self.make(rel, base=data)
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": self.base,
                                          "APPDATA": self.base}):
            chrome = [l for l in cleaner.system_locations()
                      if l.source == "Chrome"]
        self.assertEqual(
            [os.path.relpath(t, data) for t in chrome[0].targets],
            [r"Default\Cache", r"Profile 1\Code Cache"])

    def test_scan_all_removes_overlap(self):
        self.make("sub/x.tmp")
        self.make("y.tmp")
        sub = os.path.join(self.root, "sub")
        system = cleaner.ScanResult(
            [cleaner.Item(sub, "wintemp", True, 5, 0, self.root, "T")], [])
        with mock.patch.object(cleaner, "scan_system", lambda *a: system):
            items = cleaner.scan_all(self.root, ["temp"], ["wintemp"]).items
        self.assertEqual([os.path.basename(i.path) for i in items],
                         ["y.tmp", "sub"])

    def gui(self, items):
        app = cleaner_gui.create_app(self.root)
        self.addCleanup(app.master.destroy)
        app.master.withdraw()
        app.root_path = self.root
        app.show_items(items)
        return app

    def item(self, rel, size=5, caution=False):
        return cleaner.Item(os.path.join(self.root, *rel.split("/")), "log",
                            False, size, 0, caution=caution)

    def test_gui_shows_emoji_file_names(self):
        self.make("\U0001f54a.tmp")
        app = self.gui(cleaner.scan(self.root).items)
        place = app.tree.get_children("temp")[0]
        app.fill_place(place)
        row = app.tree.get_children(place)[0]
        self.assertEqual(app.tree.item(row, "text"), "☑ □.tmp")

    def test_gui_groups_sorts_and_toggles(self):
        app = self.gui([self.item("a/1.log", 1), self.item("a/x/2.log", 2),
                        self.item("b/3.log", 100), self.item("4.log", 1)])

        def labels():
            return [app.places[r][2] for r in app.tree.get_children("log")]

        self.assertEqual(labels(), ["b", "a", "（直下）"])
        app.sort_by("#0")
        self.assertEqual(labels()[:2], ["a", "b"])
        place = app.tree.get_children("log")[0]
        app.toggle(place)  # 開く前でも、中の項目すべてに反映される
        self.assertEqual(len(app.selected()), 2)
        self.assertTrue(app.tree.item("log", "text").startswith("▣"))
        app.fill_place(place)
        app.toggle(app.tree.get_children(place)[0])
        self.assertEqual(len(app.selected()), 3)
        self.assertTrue(app.tree.item(place, "text").startswith("▣"))
        app.toggle("log")
        self.assertEqual(len(app.selected()), 4)

    def test_gui_filter_limits_what_is_deleted(self):
        app = self.gui([self.item("a/1.log"), self.item("b/2.log")])
        app.filter.set("A\\ .log")
        self.assertEqual(str(app.delete_btn["state"]), "disabled")
        app.apply_filter()
        self.assertEqual([app.items[n].path for n in app.selected()],
                         [os.path.join(self.root, "a", "1.log")])
        app.filter.set("")
        app.apply_filter()
        self.assertEqual(len(app.selected()), 2)

    def test_place_of(self):
        def place(path, root):
            return cleaner.place_of(
                cleaner.Item(path, "log", False, 0, 0), root)[1]
        app = r"C:\Users\u\AppData\Local\App\x\a.log"
        self.assertEqual(place(app, "C:\\"), r"Users\u\AppData\Local\App")
        self.assertEqual(place(app, r"C:\Users\u"), r"AppData\Local\App")
        self.assertEqual(place(app, r"C:\Users\u\AppData\Local\App"), "x")
        self.assertEqual(place(r"C:\Program Files\G\l\a.log", "C:\\"),
                         r"Program Files\G")
        self.assertEqual(place(r"C:\a.log", "C:\\"), "（直下）")

    def test_trash_continues_after_failed_item(self):
        paths = [self.make("%d.tmp" % n) for n in range(5)]
        calls = []

        def shell(batch):  # 実際の動作と同じく、失敗した項目で止まる
            calls.append(list(batch))
            for path in batch:
                if path == paths[2]:
                    return 32
                os.remove(path)
            return 0
        with mock.patch.object(cleaner, "_shell_trash", shell):
            failures, aborted = cleaner._move_to_trash(paths)
        self.assertEqual((list(failures), aborted), ([paths[2]], False))
        self.assertEqual(calls, [paths, [paths[2]], paths[3:]])
    def test_trash_stops_when_user_cancels(self):
        for n in range(3):
            self.make("%d.tmp" % n)
        items = cleaner.scan(self.root).items
        with mock.patch.object(cleaner, "_shell_trash",
                               return_value=0x4C7) as shell, \
                mock.patch.object(cleaner, "TRASH_BATCH", 2):
            done, failed = cleaner.delete(items, self.root)
        self.assertEqual((len(done), len(failed)), (0, 2))
        self.assertEqual(shell.call_count, 1)
    def test_running_processes(self):
        self.assertIn("python.exe", cleaner._running_processes())

    def test_invalid_roots_are_rejected(self):
        for path in ("", "  ", os.path.join(self.root, "missing")):
            with self.assertRaises(cleaner.CleanerError, msg=path):
                cleaner.validate_root(path)
        for path in ("C:", "C:\\", "\\\\?\\C:\\"):
            self.assertEqual(cleaner.validate_root(path), "C:\\")
        self.assertEqual(cleaner.validate_root("\\\\?\\C:\\Windows").lower(),
                         "c:\\windows")

    def test_zone(self):
        home = os.path.expanduser("~")
        cases = {
            cleaner.BLOCKED: [
                r"C:\Windows", r"C:\WINDOWS\System32\x.log",
                r"C:\Windows\setup.log", r"D:\Windows\WinSxS", r"C:\Recovery",
                r"C:\Program Files\WindowsApps\a", r"C:\Windows.old\Users",
                r"C:\ProgramData\Microsoft\x"],
            cleaner.CAUTION: [
                r"C:\Windows\Temp\a.tmp", r"C:\Windows\Logs\a.log",
                r"C:\Program Files\App\a.log", r"C:\ProgramData\App",
                home + r"\AppData\Roaming\App\a.log",
                r"C:\Users\someone_else\a.tmp"],
            cleaner.NORMAL: [
                "C:\\", r"C:\work", r"C:\Users", home, home + r"\Documents\a",
                home + r"\AppData\Local\Temp\x", r"D:\Windows2\a"],
        }
        for level, paths in cases.items():
            for path in paths:
                self.assertEqual(cleaner.zone(path), level, path)

    def test_windows_folder_only_searches_allowed_places(self):
        win = os.path.join(self.root, "Win")
        for rel in ("a.log", "System32/b.log", "Logs/c.log"):
            self.make(rel, base=win)
        with mock.patch.dict(os.environ, {"SystemRoot": win}):
            for root in (win, self.root):
                items = cleaner.scan(root, ALL).items
                self.assertEqual([(os.path.basename(i.path), i.caution)
                                  for i in items], [("c.log", True)])
            blocked = os.path.join(win, "System32")
            result = cleaner.scan(blocked, ALL)
            self.assertEqual(result.items, [])
            self.assertEqual(result.skipped[0][1], cleaner.BLOCKED_REASON)
            # 候補を偽装しても、削除の直前に止まる
            path = os.path.join(blocked, "b.log")
            st = os.stat(path)
            fake = cleaner.Item(path, "log", False, st.st_size, st.st_mtime)
            done, failed = cleaner.delete([fake], self.root, True)
            self.assertEqual((done, len(failed)), ([], 1))
            self.assertTrue(os.path.exists(path))

    def test_caution_items_always_go_to_trash(self):
        self.make("App/a.log")
        self.make("b.log")
        app = os.path.join(self.root, "App")
        with mock.patch.dict(os.environ, {"ProgramData": app}), \
                mock.patch.object(cleaner, "_move_to_trash",
                                  return_value=({}, False)) as trash:
            items = cleaner.scan(self.root, ["log"]).items
            cleaner.delete(items, self.root, permanent=True)
            trash.assert_called_once_with([os.path.join(app, "a.log")])
            self.assertFalse(os.path.exists(os.path.join(self.root, "b.log")))
            # CLI は、指定がなければ要注意の項目に触れない
            self.make("b.log")
            trash.reset_mock()
            with mock.patch("builtins.print"), \
                    mock.patch("builtins.input", return_value="y"):
                cleaner.main([self.root, "-c", "log", "--delete"])
            trash.assert_called_once_with([os.path.join(self.root, "b.log")])

    def test_database_logs_and_system_files_are_kept(self):
        for rel in ("db/CURRENT", "db/000003.log", "ese/V01.chk",
                    "ese/V01.log", "app/app.log", "app/sys.log"):
            self.make(rel)
        subprocess.check_call(
            ["attrib", "+S", os.path.join(self.root, "app", "sys.log")])
        self.assertEqual(self.found(["log"]), {"app/app.log"})

    def test_standard_folders_are_kept_even_if_empty(self):
        home = os.path.join(self.root, "home")
        for rel in ("Desktop", "work/empty", "AppData/Local/App/empty"):
            os.makedirs(os.path.join(home, *rel.split("/")))
        with mock.patch.object(cleaner.os.path, "expanduser", lambda p: home):
            self.assertEqual(self.found(["empty"], min_age_days=0), {"home/work/empty"})

    def test_new_empty_folder_is_kept(self):
        os.mkdir(os.path.join(self.root, "new"))
        self.assertEqual(self.found(["empty"]), set())

    def test_whole_drive_treats_apps_as_caution(self):
        check = cleaner._needs_caution
        with mock.patch.dict(os.environ, {"SystemRoot": r"C:\Windows"}):
            self.assertTrue(check(r"C:\App\a.log", "log", "C:\\"))
            self.assertFalse(check(r"C:\App\__pycache__", "cache", "C:\\"))
            self.assertFalse(check(r"C:\App\a.log", "log", r"C:\App"))
            self.assertFalse(check(r"D:\work\a.log", "log", "D:\\"))
            self.assertFalse(check(
                os.path.expanduser(r"~\work\a.log"), "log", "C:\\"))

    def test_cancel(self):
        self.make("x.tmp")
        items = cleaner.scan(self.root).items
        event = threading.Event()
        event.set()
        with self.assertRaises(cleaner.Cancelled):
            cleaner.scan(self.root, cancel=event)
        self.assertEqual(cleaner.delete(items, self.root, True, cancel=event),
                         ([], []))

    def test_gui_caution_is_unchecked(self):
        app = self.gui([self.item("b.log", caution=True), self.item("a.log")])
        self.assertEqual(app.tree.get_children(), ("log", "caution"))
        self.assertEqual([app.items[n].path for n in app.selected()],
                         [os.path.join(self.root, "a.log")])
    def test_cli_needs_confirmation(self):
        path = self.make("x.tmp")
        with mock.patch("builtins.print"):
            self.assertEqual(cleaner.main([self.root]), 0)
            with mock.patch("builtins.input", return_value=""):
                self.assertEqual(cleaner.main([self.root, "--delete"]), 1)
            self.assertTrue(os.path.exists(path))
            with mock.patch("builtins.input", return_value="y"):
                self.assertEqual(cleaner.main(
                    [self.root, "--delete", "--permanent"]), 0)
        self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
