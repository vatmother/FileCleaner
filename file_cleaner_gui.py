"""FileCleanerの GUI。"""
import ctypes
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, font, messagebox, ttk

import file_cleaner as cleaner

ON, OFF, PARTIAL = "☑ ", "☐ ", "▣ "
CAUTION = "caution"  # 要注意の項目をまとめるグループの行 ID


def displayable(text):
    """Tk 8.6 が表示できない文字（絵文字など）を □ に置き換える。"""
    return "".join(c if ord(c) <= 0xFFFF else "□" for c in text)


class App(ttk.Frame):
    def __init__(self, master, folder=""):
        super().__init__(master, padding=12)
        self.master = master
        self.queue = queue.Queue()
        self.busy = False
        self.cancel = threading.Event()
        self.root_path = None     # 表示中の一覧を検索したフォルダ
        self.items = []           # 検索で見つかった Item
        self.placement = []       # 項目ごとの (フォルダ, 表示名)
        self.checked = set()      # チェックされた項目番号
        self.members, self.places = {}, {}
        self.leaves, self.leaf_rows = {}, {}
        self.sort_column, self.sort_reverse = "size", True
        self.filter_job = None

        master.title("FileCleaner")
        master.protocol("WM_DELETE_WINDOW", self.on_close)
        self.folder = tk.StringVar(value=folder)
        self.min_age = tk.StringVar(value="1")
        self.permanent = tk.BooleanVar(value=False)
        self.filter = tk.StringVar()
        self.filter.trace_add("write", self.on_filter)
        self.status = tk.StringVar(value="対象を選んで「検索」を押してください。")
        self.category_vars = {k: tk.BooleanVar(value=c.default)
                              for k, c in cleaner.CATEGORIES.items()}
        self.system_vars = {k: tk.BooleanVar(value=c.default)
                            for k, c in cleaner.SYSTEM_CATEGORIES.items()}
        self.build()
        self.grid(sticky="nsew")
        master.columnconfigure(0, weight=1)
        master.rowconfigure(0, weight=1)
        self.rebuild()

    def build(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(5, weight=1)

        top = ttk.Frame(self)
        top.grid(sticky="ew")
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="対象フォルダ").grid(row=0, column=0, padx=(0, 8))
        entry = ttk.Entry(top, textvariable=self.folder)
        entry.grid(row=0, column=1, sticky="ew")
        entry.bind("<Return>", lambda e: self.start_scan())
        self.browse_btn = ttk.Button(top, text="参照...", command=self.browse)
        self.browse_btn.grid(row=0, column=2, padx=8)
        self.scan_btn = ttk.Button(top, text="検索", command=self.start_scan)
        self.scan_btn.grid(row=0, column=3)

        opts = ttk.LabelFrame(self, text="フォルダ内で検索する種類", padding=8)
        opts.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        for n, (key, category) in enumerate(cleaner.CATEGORIES.items()):
            ttk.Checkbutton(opts, text=category.label,
                            variable=self.category_vars[key]).grid(
                row=n // 4, column=n % 4, sticky="w", padx=(0, 18), pady=2)
        system = ttk.LabelFrame(
            self, text="PC全体のキャッシュ（フォルダの指定は不要）", padding=8)
        system.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        for n, (key, category) in enumerate(cleaner.SYSTEM_CATEGORIES.items()):
            ttk.Checkbutton(system, text=category.label,
                            variable=self.system_vars[key]).grid(
                row=0, column=n, sticky="w", padx=(0, 18))
        age = ttk.Frame(self)
        age.grid(row=3, column=0, sticky="w", pady=8)
        ttk.Label(age, text="キャッシュ以外の一時ファイル・ログ・バックアップは、更新から").pack(side="left")
        ttk.Spinbox(age, from_=0, to=3650, width=5,
                    textvariable=self.min_age).pack(side="left", padx=4)
        ttk.Label(age, text="日以内のものを除外（Windowsの項目は最低1日）").pack(side="left")

        find = ttk.Frame(self)
        find.grid(row=4, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(find, text="絞り込み").pack(side="left")
        ttk.Entry(find, textvariable=self.filter, width=32).pack(
            side="left", padx=8)
        ttk.Button(find, text="解除", command=lambda: self.filter.set("")).pack(
            side="left")
        ttk.Label(find, text="表示中の項目だけが削除の対象です").pack(
            side="left", padx=10)

        body = ttk.Frame(self)
        body.grid(row=5, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(body, columns=("size",), selectmode="browse")
        self.tree.heading("#0", anchor="w",
                          command=lambda: self.sort_by("#0"))
        self.tree.heading("size", anchor="e",
                          command=lambda: self.sort_by("size"))
        self.tree.column("#0", width=640)
        self.tree.column("size", width=110, anchor="e", stretch=False)
        self.tree.grid(row=0, column=0, sticky="nsew")
        bar = ttk.Scrollbar(body, command=self.tree.yview)
        bar.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=bar.set)
        self.tree.bind("<Button-1>", self.on_click)
        self.tree.bind("<space>", self.on_space)
        self.tree.bind("<Button-3>", self.on_right_click)
        self.tree.bind("<<TreeviewOpen>>", self.on_open)
        self.menu = tk.Menu(self, tearoff=False)
        self.menu.add_command(label="場所を開く", command=self.open_location)

        bottom = ttk.Frame(self)
        bottom.grid(row=6, column=0, sticky="ew", pady=(10, 0))
        bottom.columnconfigure(0, weight=1)
        ttk.Label(bottom, textvariable=self.status).grid(
            row=0, column=0, columnspan=4, sticky="w", pady=(0, 6))
        ttk.Checkbutton(bottom, text="ごみ箱を使わず完全に削除",
                        variable=self.permanent).grid(
            row=1, column=0, sticky="w")
        self.cancel_btn = ttk.Button(bottom, text="中止", state="disabled",
                                     command=self.request_cancel)
        self.cancel_btn.grid(row=1, column=2, padx=(0, 8))
        self.delete_btn = ttk.Button(bottom, command=self.start_delete)
        self.delete_btn.grid(row=1, column=3)

    # --- 一覧（種類 > 場所 > 項目。項目の行は、場所を開いたときに作る） ---
    def on_click(self, event):
        # 見出しと、展開用の三角印は通常どおり動作させる
        if (self.tree.identify_region(event.x, event.y) == "heading" or
                "indicator" in self.tree.identify_element(event.x, event.y)):
            return
        self.toggle(self.tree.identify_row(event.y))

    def on_space(self, event):
        self.toggle(self.tree.focus())
        return "break"

    def on_right_click(self, event):
        row = self.tree.identify_row(event.y)
        if row in self.leaves or row in self.places:
            self.tree.selection_set(row)
            self.tree.focus(row)
            self.menu.tk_popup(event.x_root, event.y_root)

    def open_location(self):
        row = self.tree.focus()
        if row in self.leaves:
            path = self.items[self.leaves[row]].path
        elif row in self.places:
            path = self.places[row][1]
        else:
            return
        if not os.path.lexists(path):
            messagebox.showinfo("場所を開く", "すでに存在しません。")
        elif row in self.leaves:
            subprocess.Popen('explorer.exe /select,"%s"' % path)
        else:
            os.startfile(path)

    def toggle(self, row):
        if self.busy or not row:
            return
        if row in self.leaves:
            members = [self.leaves[row]]
        else:
            members = self.members[row]
        if self.checked.issuperset(members):
            self.checked.difference_update(members)
        else:
            self.checked.update(members)
        for n in members:
            if n in self.leaf_rows:
                self.refresh_leaf(self.leaf_rows[n])
        parent = self.tree.parent(row)
        while parent:
            self.refresh_node(parent)
            parent = self.tree.parent(parent)
        if row in self.members:
            self.refresh_node(row)
            for child in self.tree.get_children(row):
                if child in self.places:
                    self.refresh_node(child)
        self.update_summary()

    def refresh_leaf(self, row):
        n = self.leaves[row]
        item = self.items[n]
        text = os.path.relpath(item.path, self.placement[n][0])
        if item.caution:
            text = "[%s] %s" % (
                cleaner.ALL_CATEGORIES[item.category].label, text)
        self.tree.item(row, text=(ON if n in self.checked else OFF)
                       + displayable(text))

    def refresh_node(self, row):
        """種類または場所の行の、チェック状態・件数・サイズを更新する。"""
        members = self.members[row]
        count = sum(n in self.checked for n in members)
        mark = ON if count == len(members) else PARTIAL if count else OFF
        if row in self.places:
            label = displayable(self.places[row][2])
        elif row == CAUTION:
            label = "要注意: システムやアプリの領域。内容を確認して選択"
        else:
            label = cleaner.ALL_CATEGORIES[row].label
        self.tree.item(
            row, text="%s%s（%d / %d 件）" % (mark, label, count, len(members)),
            values=(cleaner.format_size(self.total_size(members)),))

    def total_size(self, members):
        return sum(self.items[n].size for n in members)

    def show_items(self, items, checked=None):
        """checked: チェックする項目のパス。省略時は要注意以外すべて。"""
        self.items = list(items)
        self.placement = [cleaner.place_of(i, self.root_path)
                          for i in self.items]
        self.checked = {
            n for n, i in enumerate(self.items)
            if (not i.caution if checked is None else i.path in checked)}
        self.rebuild()

    def rebuild(self):
        """絞り込みと並べ替えを反映して、一覧を作り直す。"""
        opened = {self.places[r][:2] for r in self.places
                  if self.tree.item(r, "open")}
        closed = {r for r in self.tree.get_children()
                  if not self.tree.item(r, "open")}
        self.tree.delete(*self.tree.get_children())
        self.members = {}    # 種類・場所の行 ID -> 項目番号のリスト
        self.places = {}     # 場所の行 ID -> (種類, フォルダ, 表示名)
        self.leaves = {}     # 項目の行 ID -> 項目番号
        self.leaf_rows = {}  # 項目番号 -> 項目の行 ID

        words = self.filter.get().lower().split()
        groups = {}
        for n, item in enumerate(self.items):
            # 検索したフォルダ自体のパスには一致させない
            text = (self.placement[n][1] + " " + item.path if item.base
                    else os.path.relpath(item.path, self.root_path)).lower()
            if all(w in text for w in words):
                group = CAUTION if item.caution else item.category
                groups.setdefault(group, {}).setdefault(
                    self.placement[n], []).append(n)

        for group in list(cleaner.ALL_CATEGORIES) + [CAUTION]:
            if group not in groups:
                continue
            self.tree.insert("", "end", iid=group, open=group not in closed)
            self.members[group] = [
                n for members in groups[group].values() for n in members]
            self.refresh_node(group)
            by_size = self.sort_column == "size"
            for (folder, label), members in sorted(
                    groups[group].items(),
                    key=lambda p: (self.total_size(p[1]) if by_size
                                   else p[0][1].lower()),
                    reverse=self.sort_reverse):
                row = self.tree.insert(group, "end")
                self.places[row] = (group, folder, label)
                self.members[row] = members
                self.refresh_node(row)
                self.tree.insert(row, "end")  # 開けることを示す仮の行
                if (group, folder) in opened:
                    self.fill_place(row)
                    self.tree.item(row, open=True)
        for column, text in (("#0", "項目（クリックで選択、右クリックで場所を開く）"),
                             ("size", "サイズ")):
            if column == self.sort_column:
                text += " ▼" if self.sort_reverse else " ▲"
            self.tree.heading(column, text=text)
        self.update_summary()

    def on_open(self, event):
        row = self.tree.focus()
        if row in self.places:
            self.fill_place(row)

    def fill_place(self, row):
        """場所の行の下に、項目の行を作る。"""
        members = self.members[row]
        if members[0] in self.leaf_rows:
            return
        self.tree.delete(*self.tree.get_children(row))
        for n in sorted(members, key=lambda n: (
                self.items[n].size if self.sort_column == "size"
                else self.items[n].path.lower()), reverse=self.sort_reverse):
            leaf = self.tree.insert(
                row, "end",
                values=(cleaner.format_size(self.items[n].size),))
            self.leaves[leaf] = n
            self.leaf_rows[n] = leaf
            self.refresh_leaf(leaf)

    def sort_by(self, column):
        if column == self.sort_column:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column = column
            self.sort_reverse = column == "size"
        self.rebuild()

    def on_filter(self, *args):
        # 入力のたびに作り直さず、入力が止まってから反映する
        if self.filter_job:
            self.after_cancel(self.filter_job)
        self.filter_job = self.after(300, self.apply_filter)
        self.delete_btn.configure(state="disabled")

    def apply_filter(self):
        self.filter_job = None
        self.rebuild()

    def selected(self):
        """削除の対象（表示中で、チェックされている項目）の番号を返す。"""
        return [n for group in self.tree.get_children()
                for n in self.members[group] if n in self.checked]

    def update_summary(self):
        selected = self.selected()
        self.delete_btn.configure(
            text="選択した %d 件を削除 (%s)" % (
                len(selected), cleaner.format_size(self.total_size(selected))),
            state="normal" if selected and not self.busy
            and not self.filter_job else "disabled")

    # --- 処理（別スレッドで実行し、画面はキュー経由で更新する） ---
    def browse(self):
        path = filedialog.askdirectory(initialdir=self.folder.get() or None)
        if path:
            self.folder.set(os.path.normpath(path))

    def request_cancel(self):
        self.cancel.set()
        self.cancel_btn.configure(state="disabled")

    def run(self, work, on_done):
        self.busy = True
        self.cancel.clear()
        self.cancel_btn.configure(state="normal")
        for button in (self.scan_btn, self.browse_btn):
            button.configure(state="disabled")
        self.update_summary()

        def target():
            try:
                self.queue.put(("done", work()))
            except Exception as e:  # 画面側で必ず利用者に知らせる
                self.queue.put(("error", e))

        threading.Thread(target=target).start()
        self.poll(on_done)

    def poll(self, on_done):
        try:
            while True:
                kind, value = self.queue.get_nowait()
                if kind == "progress":
                    self.status.set(value)
                    continue
                self.busy = False
                self.cancel_btn.configure(state="disabled")
                for button in (self.scan_btn, self.browse_btn):
                    button.configure(state="normal")
                self.update_summary()
                if isinstance(value, cleaner.Cancelled):
                    self.status.set(str(value))
                elif kind == "error":
                    self.status.set("エラーが発生しました。")
                    messagebox.showerror("エラー", displayable(str(value)))
                else:
                    on_done(value)
                return
        except queue.Empty:
            self.after(100, self.poll, on_done)

    def start_scan(self):
        if self.busy:
            return
        categories = [k for k, v in self.category_vars.items() if v.get()]
        system = [k for k, v in self.system_vars.items() if v.get()]
        try:
            root = None
            if self.folder.get().strip() or not system:
                root = cleaner.validate_root(self.folder.get())
            if not categories and not system:
                raise cleaner.CleanerError("検索する種類を選んでください。")
            try:
                age = float(self.min_age.get())
            except ValueError:
                age = -1
            if not 0 <= age <= 3650:
                raise cleaner.CleanerError("除外日数は 0〜3650 で入力してください。")
        except cleaner.CleanerError as e:
            messagebox.showwarning("確認", str(e))
            return
        self.folder.set(root or "")
        self.root_path = root
        self.show_items([])
        self.status.set("検索中...")

        def finished(result):
            self.show_items(result.items)
            text = "%d 件見つかりました。" % len(result.items)
            if result.skipped and result.skipped[0] == (
                    root, cleaner.BLOCKED_REASON):
                text += "指定したフォルダは、" + cleaner.BLOCKED_REASON + "です。"
            elif result.skipped:
                text += "（保護された場所・リンクなど %d 件は対象外）" % len(result.skipped)
            self.status.set(text)

        def report(count):
            self.queue.put(("progress", "検索中... %d フォルダ" % count))

        self.run(lambda: cleaner.scan_all(root, categories, system, age,
                                          self.cancel, report), finished)

    def start_delete(self):
        items = [self.items[n] for n in self.selected()]
        if self.busy or self.filter_job or not items:
            return
        permanent = self.permanent.get()
        root = self.root_path
        if permanent:
            text = "%d 件を完全に削除します。\n元に戻せません。よろしいですか？"
        else:
            text = "%d 件をごみ箱へ移動します。よろしいですか？"
        text = text % len(items) + "\n"
        for key, category in cleaner.ALL_CATEGORIES.items():
            group = [i for i in items if i.category == key]
            if group:
                text += "\n・%s: %d 件（%s）" % (
                    category.label, len(group),
                    cleaner.format_size(sum(i.size for i in group)))
        if any(i.base is None for i in items):
            text += "\n\n対象フォルダ: " + displayable(root)
        try:
            running = cleaner.running_browsers(items)
        except OSError as e:
            messagebox.showerror("エラー", str(e))
            return
        if running:
            text += ("\n\n起動中のブラウザ: %s\n"
                     "このまま進めると、これらのキャッシュは削除されません。"
                     "先にブラウザを終了してください（Edge などは、ウィンドウを"
                     "閉じても裏で動いていることがあります）。"
                     % "、".join(running))
        if not messagebox.askyesno("削除の確認", text, icon="warning",
                                   default="no"):
            return
        caution = [i for i in items if i.caution]
        if caution and not messagebox.askyesno(
                "要注意の項目が含まれています",
                "システムやアプリの領域にある %d 件が選択されています。\n"
                "削除すると、アプリが正しく動かなくなることがあります。\n"
                "（元に戻せるよう、必ずごみ箱へ移動します）\n\n%s%s\n\n"
                "本当に削除しますか？" % (
                    len(caution),
                    displayable("\n".join(i.path for i in caution[:8])),
                    "\nほか %d 件" % (len(caution) - 8)
                    if len(caution) > 8 else ""),
                icon="warning", default="no"):
            return

        def work():
            return cleaner.delete(
                items, root, permanent,
                lambda n, total: self.queue.put(
                    ("progress", "削除中... %d / %d" % (n, total))),
                self.cancel)

        def finished(result):
            done, failed = result
            gone = {i.path for i in done}
            keep = {self.items[n].path for n in self.checked}
            self.show_items([i for i in self.items if i.path not in gone],
                            keep)
            size = cleaner.format_size(sum(i.size for i in done))
            stopped = len(done) + len(failed) < len(items)
            self.status.set("%s%d 件（%s）を%s。" % (
                "中止しました。" if stopped else "", len(done), size,
                "削除しました" if permanent else "ごみ箱へ移動しました"))
            if failed:
                lines = ["%s\n  %s" % (i.path, why) for i, why in failed[:10]]
                if len(failed) > 10:
                    lines.append("ほか %d 件" % (len(failed) - 10))
                messagebox.showwarning(
                    "削除できなかった項目（%d 件）" % len(failed),
                    displayable("\n".join(lines)))

        self.run(work, finished)

    def on_close(self):
        if self.busy:
            messagebox.showinfo("処理中", "処理が終わるまで待つか、「中止」を押してください。")
        else:
            self.master.destroy()


def create_app(folder=""):
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    root = tk.Tk()
    scale = root.winfo_fpixels("1i") / 96
    root.geometry("%dx%d" % (900 * scale, 760 * scale))
    root.minsize(int(760 * scale), int(540 * scale))
    line = font.nametofont("TkDefaultFont").metrics("linespace")
    ttk.Style().configure("Treeview", rowheight=int(line * 1.4))
    return App(root, folder)


if __name__ == "__main__":
    create_app(sys.argv[1] if len(sys.argv) > 1 else "").mainloop()
