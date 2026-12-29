"""指定フォルダ内の不要ファイルとキャッシュを検索・削除する（本体 + CLI）。

使い方:
    python file_cleaner.py フォルダ                 一覧表示のみ（削除しない）
    python file_cleaner.py フォルダ --delete        確認のうえ、ごみ箱へ移動
    python file_cleaner.py フォルダ --delete --permanent   確認のうえ、完全に削除
    python file_cleaner.py --system                 ブラウザとWindowsのキャッシュを一覧表示
"""
import argparse
import ctypes
import fnmatch
import os
import pathlib
import stat
import sys
import time
from collections import OrderedDict, namedtuple
from ctypes import wintypes

Category = namedtuple("Category", "label default use_age")
# base, source: PC 全体のキャッシュの場合だけ、その場所と表示名が入る
Item = namedtuple("Item", "path category is_dir size mtime base source "
                  "caution", defaults=(None, "", False))
# targets が None なら base 直下の古い項目、リストならそのフォルダだけが対象
Location = namedtuple("Location", "source category base targets process")
ScanResult = namedtuple("ScanResult", "items skipped")

# use_age: 更新直後のファイル（使用中の可能性がある）を除外する対象かどうか
CATEGORIES = OrderedDict([
    ("cache", Category("キャッシュ", True, False)),
    ("temp", Category("一時ファイル", True, True)),
    ("system", Category("OSの自動生成ファイル", True, False)),
    ("log", Category("ログ (*.log)", False, True)),
    ("backup", Category("バックアップ (*.bak, *.old, *~)", False, True)),
    ("checkpoint", Category("Jupyterチェックポイント", False, False)),
    ("empty", Category("空のフォルダ", False, True)),
])
SYSTEM_CATEGORIES = OrderedDict([
    ("browser", Category("ブラウザのキャッシュ", True, False)),
    ("wintemp", Category("Windowsの一時ファイル", True, True)),
    ("wincache", Category("Windowsのキャッシュ", True, True)),
])
ALL_CATEGORIES = OrderedDict(
    list(CATEGORIES.items()) + list(SYSTEM_CATEGORIES.items()))
DEFAULT_CATEGORIES = [k for k, c in CATEGORIES.items() if c.default]

DIR_RULES = {
    "__pycache__": "cache",
    ".pytest_cache": "cache",
    ".mypy_cache": "cache",
    ".ruff_cache": "cache",
    ".sass-cache": "cache",
    ".parcel-cache": "cache",
    ".ipynb_checkpoints": "checkpoint",
}
FILE_RULES = [
    ("*.tmp", "temp"),
    ("*.temp", "temp"),
    ("~$*", "temp"),
    ("*.crdownload", "temp"),
    ("thumbs.db", "system"),
    ("ehthumbs.db", "system"),
    (".ds_store", "system"),
    ("*.log", "log"),
    ("*.bak", "backup"),
    ("*.old", "backup"),
    ("*~", "backup"),
]
# 中身を壊すと復旧が難しいため、立ち入らないフォルダ
PROTECTED_DIRS = {".git", ".hg", ".svn", "node_modules",
                  "$recycle.bin", "system volume information"}

# Cookie、履歴、パスワード、サイトのオフラインデータは含めない
CHROMIUM_CACHES = [
    "Cache", "Code Cache", "GPUCache", "DawnCache", "DawnGraphiteCache",
    "DawnWebGPUCache", "ShaderCache", "GrShaderCache", "GraphiteDawnCache",
    "GPUPersistentCache",
]
FIREFOX_CACHES = ["cache2", "startupCache", "shader-cache"]
# (表示名, 環境変数, 相対パス, プロセス名)
CHROMIUM_BROWSERS = [
    ("Chrome", "LOCALAPPDATA", r"Google\Chrome\User Data", "chrome.exe"),
    ("Edge", "LOCALAPPDATA", r"Microsoft\Edge\User Data", "msedge.exe"),
    ("Brave", "LOCALAPPDATA", r"BraveSoftware\Brave-Browser\User Data",
     "brave.exe"),
    ("Vivaldi", "LOCALAPPDATA", r"Vivaldi\User Data", "vivaldi.exe"),
    ("Opera", "LOCALAPPDATA", r"Opera Software\Opera Stable", "opera.exe"),
    ("Opera", "APPDATA", r"Opera Software\Opera Stable", "opera.exe"),
]

NORMAL, CAUTION, BLOCKED = "normal", "caution", "blocked"
BLOCKED_REASON = "Windowsの動作に必要な場所のため対象外"
# ドライブ直下にある、中身を候補にしないフォルダ
BLOCKED_TOP = {
    "$recycle.bin", "system volume information", "recovery", "boot", "efi",
    "$winreagent", "$windows.~bt", "$windows.~ws", "$sysreset",
    "config.msi", "msocache", "windows.old",
}
# Windows フォルダの中で、候補にしてよい場所。ここ以外は候補にしない
WINDOWS_ALLOWED = {"temp", "logs", "debug"}
PROGRAM_TOP = {"program files", "program files (x86)", "programdata"}
PROGRAM_BLOCKED = {"windowsapps", "microsoft", "package cache"}

REPARSE_POINT = 0x400
SYSTEM_ATTRIBUTE = 0x4
TRASH_BATCH = 100               # まとめてごみ箱へ移す件数
USER_CANCELLED = {0x75, 0x4C7}  # 警告画面で利用者が中止したときのコード


class CleanerError(Exception):
    """利用者にそのまま表示するエラー。"""


class Cancelled(CleanerError):
    """利用者が検索を中止した。"""


def _is_link(st):
    """シンボリックリンクまたはジャンクションなら True。"""
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & REPARSE_POINT)


def _norm(path):
    return os.path.normcase(os.path.abspath(path))


def _is_inside(path, parent):
    return path == parent or path.startswith(parent.rstrip("\\/") + os.sep)


def validate_root(root):
    """対象フォルダを検証し、実際の場所を表す絶対パスを返す。

    場所による制限はここでは行わず、項目ごとに zone() で判定する。
    """
    if not root or not root.strip():
        raise CleanerError("フォルダを指定してください。")
    root = root.strip().strip('"')
    if len(root) == 2 and root[1] == ":":
        root += os.sep  # "C:" はドライブの現在位置を指してしまうため
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        raise CleanerError("フォルダが見つかりません: " + root)
    try:
        # リンクや短縮名などの別名で zone() の判定をすり抜けないようにする
        return str(pathlib.Path(root).resolve())
    except (OSError, RuntimeError):
        return root


def zone(path):
    """場所の危険度を返す。

    BLOCKED: 候補にしない / CAUTION: 要注意として扱う / NORMAL: 通常
    """
    path = _norm(path)
    parts = os.path.splitdrive(path)[1].strip(os.sep).split(os.sep)
    env = os.environ.get
    if parts[0] in BLOCKED_TOP:
        return BLOCKED

    windows = env("SystemRoot") and _norm(env("SystemRoot"))
    if windows and _is_inside(path, windows):
        inner = path[len(windows):].strip(os.sep).split(os.sep)
    elif parts[0] == "windows":
        inner = parts[1:] or [""]
    else:
        inner = None
    if inner is not None:
        return CAUTION if inner[0] in WINDOWS_ALLOWED else BLOCKED

    if parts[0] in PROGRAM_TOP:
        return BLOCKED if parts[1:2] and parts[1] in PROGRAM_BLOCKED else CAUTION
    for name in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432",
                 "ProgramData"):
        if env(name) and _is_inside(path, _norm(env(name))):
            return CAUTION

    home = _norm(os.path.expanduser("~"))
    if _is_inside(path, home):
        inner = path[len(home):].strip(os.sep).split(os.sep)
        if inner[0] != "appdata" or inner[1:3] == ["local", "temp"]:
            return NORMAL
        return CAUTION
    if parts[0] == "users" and len(parts) > 1:
        return CAUTION  # ほかのユーザーのフォルダ
    for name in ("APPDATA", "LOCALAPPDATA"):
        if env(name) and _is_inside(path, _norm(env(name))):
            return CAUTION
    return NORMAL


def _needs_caution(path, category, root):
    """要注意として扱う項目なら True。"""
    if zone(path) == CAUTION:
        return True
    # システムドライブ全体の検索では、直下に入ったアプリのデータと利用者の
    # データを区別できない。再生成されるキャッシュ以外は要注意にする
    drive, rest = os.path.splitdrive(_norm(path))
    system_drive = os.path.splitdrive(_norm(os.environ.get("SystemRoot", "")))[0]
    return (_norm(root) == drive + os.sep and drive == system_drive
            and category != "cache"
            and rest.strip(os.sep).split(os.sep)[0] != "users")


def _is_windows_dir(path):
    """Windows フォルダ自身なら True。許可した下位フォルダへ進むために使う。"""
    path = _norm(path)
    root = os.environ.get("SystemRoot")
    return (os.path.splitdrive(path)[1] == os.sep + "windows"
            or bool(root) and path == _norm(root))


def _keep_if_empty(path):
    """空でも残すべきフォルダなら True（ドライブ直下、デスクトップなど）。"""
    path = _norm(path)
    parent = os.path.dirname(path)
    home = _norm(os.path.expanduser("~"))
    return (zone(path) != NORMAL or os.path.dirname(parent) == parent
            or _is_inside(home, path) or parent == home)

def _match_file(name, folder_names):
    lower = name.lower()
    if lower.endswith((".pyc", ".pyo")):
        # 元の .py がない .pyc は、それ自体がプログラム本体の可能性がある
        return "cache" if lower[:-1] in folder_names else None
    for pattern, category in FILE_RULES:
        if fnmatch.fnmatchcase(lower, pattern):
            return category
    return None


def _touched(st):
    """最終更新と作成のうち新しい方。展開直後の古いファイルも新しいとみなす。"""
    return max(st.st_mtime, st.st_ctime)


def _tree_info(path):
    """(合計サイズ, 最も新しい日時) を返す。リンク先は調べない。"""
    total, newest = 0, _touched(os.lstat(path))
    stack = [path]
    while stack:
        with os.scandir(stack.pop()) as it:
            for entry in it:
                st = entry.stat(follow_symlinks=False)
                newest = max(newest, _touched(st))
                if _is_link(st):
                    continue
                if stat.S_ISDIR(st.st_mode):
                    stack.append(entry.path)
                else:
                    total += st.st_size
    return total, newest


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise Cancelled("中止しました。")


def _has_database(names):
    """LevelDB や ESE の *.log は記録ではなくデータ本体なので見分ける。"""
    return any(n == "current" or n.startswith("manifest-")
               or n.endswith((".chk", ".edb")) for n in names)


def scan(root, categories=None, min_age_days=1, cancel=None, progress=None):
    """root 以下を検索する。ファイルは変更しない。

    cancel: threading.Event / progress: 調べたフォルダ数を受け取る関数
    """
    root = validate_root(root)
    wanted = set(DEFAULT_CATEGORIES if categories is None else categories)
    unknown = wanted - set(CATEGORIES)
    if unknown:
        raise CleanerError("不明な種類です: " + ", ".join(sorted(unknown)))
    newest = time.time() - min_age_days * 86400
    items, skipped = [], []
    count = 0

    def visit(folder):
        """folder を調べ、ファイルを一切含まない場合に True を返す。"""
        nonlocal count
        _check_cancel(cancel)
        count += 1
        if progress and count % 200 == 0:
            progress(count)
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
        except OSError as e:
            skipped.append((folder, e.strerror or str(e)))
            return False
        names = {e.name.lower() for e in entries}
        has_database = "log" in wanted and _has_database(names)
        is_empty = True
        empty_children = []
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
                if _is_link(st):
                    skipped.append((entry.path, "リンクのため対象外"))
                    is_empty = False
                    continue
                if stat.S_ISDIR(st.st_mode):
                    lower = entry.name.lower()
                    if lower in PROTECTED_DIRS:
                        is_empty = False
                        continue
                    level = zone(entry.path)
                    if level == BLOCKED and not _is_windows_dir(entry.path):
                        is_empty = False
                        skipped.append((entry.path, BLOCKED_REASON))
                        continue
                    category = DIR_RULES.get(lower)
                    if category:
                        is_empty = False
                        if category in wanted and level != BLOCKED:
                            items.append(Item(
                                entry.path, category, True,
                                _tree_info(entry.path)[0], st.st_mtime,
                                caution=_needs_caution(
                                    entry.path, category, root)))
                    elif (visit(entry.path)
                          and not _keep_if_empty(entry.path)
                          and _touched(st) <= newest):
                        empty_children.append(Item(
                            entry.path, "empty", True, 0, st.st_mtime,
                            caution=_needs_caution(
                                entry.path, "empty", root)))
                    else:
                        is_empty = False
                    continue

                is_empty = False
                category = _match_file(entry.name, names)
                if category not in wanted:
                    continue
                if category == "log" and has_database:
                    continue
                if (category != "system"
                        and st.st_file_attributes & SYSTEM_ATTRIBUTE):
                    continue
                if CATEGORIES[category].use_age and st.st_mtime > newest:
                    continue
                level = zone(entry.path)
                if level == BLOCKED:
                    continue
                # 一覧から得た情報は古いことがあるため、候補だけ読み直す
                st = os.lstat(entry.path)
                if CATEGORIES[category].use_age and st.st_mtime > newest:
                    continue
                items.append(Item(entry.path, category, False, st.st_size,
                                  st.st_mtime, caution=_needs_caution(
                                      entry.path, category, root)))
            except OSError as e:
                is_empty = False
                skipped.append((entry.path, e.strerror or str(e)))
        # 親ごと空なら、親だけを候補にする（root 自身は候補にしない）
        if "empty" in wanted and (not is_empty or folder == root
                                  or _keep_if_empty(folder)):
            items.extend(empty_children)
        return is_empty

    if zone(root) == BLOCKED and not _is_windows_dir(root):
        return ScanResult([], [(root, BLOCKED_REASON)])
    visit(root)
    order = list(CATEGORIES)
    items.sort(key=lambda i: (order.index(i.category), i.path.lower()))
    return ScanResult(items, skipped)

def _subdirs(path):
    try:
        with os.scandir(path) as it:
            return sorted(e.path for e in it
                          if e.is_dir(follow_symlinks=False))
    except OSError:
        return []


def system_locations():
    """この PC に存在する、ブラウザと Windows のキャッシュの場所を返す。"""
    found = []

    def add(source, category, base, targets=None, process=None):
        if os.path.isdir(base) and (targets is None or targets):
            found.append(Location(source, category, os.path.abspath(base),
                                  targets, process))

    env = os.environ.get
    local = env("LOCALAPPDATA")
    for source, variable, rel, process in CHROMIUM_BROWSERS:
        if not env(variable):
            continue
        base = os.path.join(env(variable), rel)
        profiles = [base] + [
            d for d in _subdirs(base)
            if os.path.basename(d) == "Default"
            or os.path.isfile(os.path.join(d, "Preferences"))]
        add(source, "browser", base,
            [os.path.join(d, name) for d in profiles
             for name in CHROMIUM_CACHES
             if os.path.isdir(os.path.join(d, name))], process)
    if local:
        base = os.path.join(local, r"Mozilla\Firefox\Profiles")
        add("Firefox", "browser", base,
            [os.path.join(d, name) for d in _subdirs(base)
             for name in FIREFOX_CACHES
             if os.path.isdir(os.path.join(d, name))], "firefox.exe")

    # TEMP が通常と違う場所を指していたら、対象にしない
    temp = env("TEMP")
    if temp and {"temp", "tmp"} & set(_norm(temp).lower().split(os.sep)):
        try:
            temp = validate_root(temp)
            home = _norm(os.path.expanduser("~"))
            if zone(temp) == NORMAL and not _is_inside(home, _norm(temp)):
                add("ユーザー", "wintemp", temp)
        except CleanerError:
            pass
    if env("SystemRoot"):
        add("Windows", "wintemp", os.path.join(env("SystemRoot"), "Temp"))
    if local:
        # INetCache 全体には Outlook で開いた添付ファイルも入るため、IE に限る
        add("INetCache", "wincache",
            os.path.join(local, r"Microsoft\Windows\INetCache\IE"))
        add("DirectX", "wincache", os.path.join(local, "D3DSCache"))
    return found


def scan_system(categories=None, min_age_days=1, cancel=None):
    """ブラウザと Windows のキャッシュを検索する。ファイルは変更しない。"""
    wanted = set(SYSTEM_CATEGORIES if categories is None else categories)
    # 使用中のファイルを避けるため、最低 1 日は必ず空ける
    newest_allowed = time.time() - max(1, min_age_days) * 86400
    items, skipped = [], []
    for loc in system_locations():
        if loc.category not in wanted:
            continue
        paths = loc.targets
        if paths is None:
            try:
                paths = [os.path.join(loc.base, n)
                         for n in sorted(os.listdir(loc.base), key=str.lower)]
            except OSError as e:
                reason = e.strerror or str(e)
                if isinstance(e, PermissionError):
                    reason += "（管理者として実行すると対象になります）"
                skipped.append((loc.base, reason))
                continue
        for path in paths:
            _check_cancel(cancel)
            try:
                st = os.lstat(path)
                if _is_link(st):
                    skipped.append((path, "リンクのため対象外"))
                    continue
                is_dir = stat.S_ISDIR(st.st_mode)
                size, newest = (_tree_info(path) if is_dir
                                else (st.st_size, _touched(st)))
                if loc.targets is None and newest > newest_allowed:
                    continue
                if loc.category != "wintemp" and size == 0:
                    continue
                items.append(Item(path, loc.category, is_dir, size,
                                  newest if is_dir else st.st_mtime,
                                  loc.base, loc.source))
            except OSError as e:
                skipped.append((path, e.strerror or str(e)))
    order = list(SYSTEM_CATEGORIES)
    items.sort(key=lambda i: order.index(i.category))
    return ScanResult(items, skipped)


def scan_all(root, categories, system_categories, min_age_days=1,
             cancel=None, progress=None):
    """フォルダと PC 全体のキャッシュをまとめて検索し、重複を除く。"""
    system = (scan_system(system_categories, min_age_days, cancel)
              if system_categories else ScanResult([], []))
    if not (root and categories):
        return system
    folder = scan(root, categories, min_age_days, cancel, progress)
    covered = {_norm(i.path) for i in system.items}

    def is_covered(path):
        path = _norm(path)
        while path not in covered:
            parent = os.path.dirname(path)
            if parent == path:
                return False
            path = parent
        return True

    return ScanResult(
        [i for i in folder.items if not is_covered(i.path)] + system.items,
        folder.skipped + system.skipped)


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _running_processes():
    """実行中のプロセス名（小文字）の集合を返す。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD] * 2
    for name in ("Process32FirstW", "Process32NextW"):
        getattr(kernel32, name).argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.CreateToolhelp32Snapshot(0x2, 0)
    if handle == ctypes.c_void_p(-1).value:
        raise OSError("実行中のプログラムを確認できません")
    try:
        entry = _PROCESSENTRY32W(dwSize=ctypes.sizeof(_PROCESSENTRY32W))
        names = set()
        ok = kernel32.Process32FirstW(handle, ctypes.byref(entry))
        while ok:
            names.add(entry.szExeFile.lower())
            ok = kernel32.Process32NextW(handle, ctypes.byref(entry))
        return names
    finally:
        kernel32.CloseHandle(handle)


def running_browsers(items):
    """items に含まれるブラウザのうち、起動中のものの表示名を返す。"""
    sources = {i.source for i in items if i.category == "browser"}
    if not sources:
        return []
    running = _running_processes()
    return sorted({loc.source for loc in system_locations()
                   if loc.source in sources and loc.process in running})


def _check_not_in_use(path):
    """フォルダ内に使用中のファイルがあれば OSError にする。

    Windows では、中のファイルが開かれているフォルダは改名できない。
    一部だけ消えて動作中のプログラムが壊れるのを防ぐ。
    """
    probe = path + ".cleaning"
    try:
        os.rename(path, probe)
    except OSError:
        raise OSError("使用中、または権限がありません")
    for _ in range(20):
        try:
            os.rename(probe, path)
            return
        except OSError:
            time.sleep(0.1)
    raise OSError("名前を元に戻せませんでした: " + probe)


def _check_system_item(item, locations):
    """PC 全体のキャッシュとして削除してよい項目かを確認する。"""
    path = _norm(item.path)
    for loc in locations:
        if _norm(loc.base) != _norm(item.base) or loc.category != item.category:
            continue
        if loc.targets is None:
            allowed = os.path.dirname(path) == _norm(loc.base)
        else:
            allowed = path in {_norm(t) for t in loc.targets}
        if not allowed:
            continue
        if loc.process and loc.process in _running_processes():
            raise OSError("%s が起動中です。終了してからやり直してください"
                          % loc.source)
        if item.is_dir:
            if loc.targets is None and _tree_info(item.path)[1] > item.mtime:
                raise OSError("検索後に変更されています")
            _check_not_in_use(item.path)
        return
    raise OSError("対象の場所ではありません")


class _SHFILEOPSTRUCTW(ctypes.Structure):
    if ctypes.sizeof(ctypes.c_void_p) == 4:
        _pack_ = 1
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", ctypes.c_void_p),
        ("pTo", ctypes.c_void_p),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


def _shell_trash(paths):
    """paths をまとめてごみ箱へ送り、Windows の結果コードを返す。"""
    FO_DELETE = 3
    # SILENT | NOCONFIRMATION | ALLOWUNDO | NOERRORUI | WANTNUKEWARNING
    # WANTNUKEWARNING: ごみ箱に入らない場合は、黙って消さずに警告を出す
    flags = 0x4 | 0x10 | 0x40 | 0x400 | 0x4000
    # パスを NUL で区切り、最後は二重の NUL で終える（1 つは自動で付く）
    source = ctypes.create_unicode_buffer("\0".join(paths) + "\0")
    op = _SHFILEOPSTRUCTW(wFunc=FO_DELETE,
                          pFrom=ctypes.addressof(source), fFlags=flags)
    initialized = ctypes.windll.ole32.CoInitialize(None) >= 0
    try:
        return ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    finally:
        if initialized:
            ctypes.windll.ole32.CoUninitialize()


def _move_to_trash(paths):
    """paths をごみ箱へ移し、({失敗したパス: 理由}, 中止されたか) を返す。"""
    failures = {}
    # 長いパスは Windows 側で失敗し、まとめた全体を巻き込むため別に扱う
    queue = [[p for p in paths if len(p) < 250]]
    queue += [[p] for p in paths if len(p) >= 250]
    while queue:
        group = queue.pop(0)
        if not group:
            continue
        code = _shell_trash(group)
        left = [p for p in group if os.path.lexists(p)]
        if left and code in USER_CANCELLED:
            left += [p for g in queue for p in g]
            failures.update((p, "中止されました") for p in left)
            return failures, True
        if left and len(group) == 1:
            failures[group[0]] = (
                "ごみ箱へ移動できません（使用中、または権限不足など。"
                "コード 0x%X）" % code)
        elif left:
            # 失敗した項目で止まるため、残りの先頭だけを単独でやり直し、
            # 後ろは再びまとめて処理する
            queue[:0] = [left[:1], left[1:]]
    return failures, False

def _remove_permanently(path):
    st = os.lstat(path)
    if stat.S_ISDIR(st.st_mode) or os.path.isdir(path):
        if _is_link(st):
            os.rmdir(path)  # リンクだけを外し、リンク先には触れない
            return
        for name in os.listdir(path):
            _remove_permanently(os.path.join(path, name))
        os.rmdir(path)
    else:
        os.remove(path)


def _check_unchanged(item, root):
    """検索後に状況が変わっていないことを、削除の直前に確認する。"""
    path = _norm(item.path)
    if path == _norm(root) or not _is_inside(path, _norm(root)):
        raise OSError("対象フォルダの外です")
    # 途中のフォルダがリンクに置き換わっていないかも確認する
    current = path
    while current != _norm(root):
        st = os.lstat(current)
        if _is_link(st):
            raise OSError("リンクに変わっています")
        current = os.path.dirname(current)
    st = os.lstat(item.path)
    if stat.S_ISDIR(st.st_mode) != item.is_dir:
        raise OSError("検索後に変更されています")
    if not item.is_dir and (st.st_size, st.st_mtime) != (item.size, item.mtime):
        raise OSError("検索後に変更されています")
    if item.category == "empty":
        for base, dirs, files in os.walk(item.path):
            if files or any(_is_link(os.lstat(os.path.join(base, d)))
                            for d in dirs):
                raise OSError("空ではなくなっています")


def delete(items, root, permanent=False, progress=None, cancel=None):
    """items を削除し、(成功した Item のリスト, [(Item, 理由)]) を返す。

    要注意の場所にある項目は、permanent でも必ずごみ箱へ移す。
    """
    if any(i.base is None for i in items):
        root = validate_root(root)
    locations = system_locations() if any(i.base for i in items) else []
    done, failed = [], []

    def finish(item, reason=""):
        if reason:
            failed.append((item, reason))
        else:
            done.append(item)
        if progress:
            progress(len(done) + len(failed), len(items))

    def is_cancelled():
        return cancel is not None and cancel.is_set()

    for start in range(0, len(items), TRASH_BATCH):
        to_trash = []
        for item in items[start:start + TRASH_BATCH]:
            if is_cancelled():
                return done, failed
            try:
                level = NORMAL if item.base else zone(item.path)
                if level == BLOCKED:
                    raise OSError(BLOCKED_REASON)
                _check_unchanged(item, item.base or root)
                if item.base:
                    _check_system_item(item, locations)
                if permanent and level == NORMAL and not item.caution:
                    _remove_permanently(item.path)
                    finish(item)
                else:
                    to_trash.append(item)
            except OSError as e:
                finish(item, e.strerror or str(e))
        if not to_trash:
            continue
        failures, aborted = _move_to_trash([i.path for i in to_trash])
        for item in to_trash:
            finish(item, failures.get(item.path, ""))
        if aborted:
            break
    return done, failed


def place_of(item, root):
    """一覧でまとめる単位として、(フォルダの絶対パス, 表示名) を返す。

    アプリの領域ではアプリごと、それ以外では root の 1 つ下のフォルダごと。
    """
    if item.base:
        return item.base, "%s（%s）" % (item.source, item.base)

    def split(path):
        drive, rest = os.path.splitdrive(path)
        return drive, [p for p in rest.split(os.sep) if p]

    drive, parts = split(os.path.dirname(item.path))
    lower = [p.lower() for p in parts]
    if "appdata" in lower:
        depth = lower.index("appdata") + 3  # AppData\Local\アプリ名
    elif lower and lower[0] == "users":
        depth = 3
    elif lower and (lower[0] in PROGRAM_TOP or lower[0] == "windows"):
        depth = 2
    else:
        depth = 1
    depth = max(depth, len(split(root)[1]) + 1)
    folder = drive + os.sep + os.sep.join(parts[:depth])
    label = os.path.relpath(folder, root)
    return folder, "（直下）" if label == os.curdir else label

def format_size(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return ("%d %s" if unit == "B" else "%.1f %s") % (size, unit)
        size /= 1024.0
    return "%.1f TB" % size


def main(argv=None):
    # cp932 で表せない文字がファイル名にあっても止まらないようにする
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(
        description="指定フォルダ内の不要ファイルとキャッシュを検索・削除します。",
        epilog="種類: " + ", ".join(
            "%s=%s" % (k, c.label) for k, c in CATEGORIES.items()))
    parser.add_argument("folder", nargs="?", help="対象フォルダ")
    parser.add_argument("--system", action="store_true",
                        help="ブラウザとWindowsのキャッシュも対象にする")
    parser.add_argument("-c", "--categories", nargs="+", metavar="種類",
                        choices=list(CATEGORIES),
                        help="検索する種類（既定: %s）"
                             % " ".join(DEFAULT_CATEGORIES))
    parser.add_argument("--min-age", type=float, default=1, metavar="日数",
                        help="一時ファイル・ログ・バックアップのうち、更新から"
                             "この日数以内のものを除外（既定: 1）")
    parser.add_argument("--delete", action="store_true",
                        help="確認のうえ、ごみ箱へ移動する")
    parser.add_argument("--permanent", action="store_true",
                        help="--delete と併用し、ごみ箱を使わず完全に削除する")
    parser.add_argument("--include-caution", action="store_true",
                        help="[要注意] の項目も削除する（必ずごみ箱へ移動）")
    args = parser.parse_args(argv)
    if args.permanent and not args.delete:
        parser.error("--permanent は --delete と併用してください")
    if not args.folder and not args.system:
        parser.error("対象フォルダか --system を指定してください")

    try:
        root = validate_root(args.folder) if args.folder else None
        result = scan_all(root, args.categories or DEFAULT_CATEGORIES,
                          list(SYSTEM_CATEGORIES) if args.system else [],
                          args.min_age)
    except CleanerError as e:
        print("エラー: %s" % e, file=sys.stderr)
        return 2

    for item in result.items:
        print("%s[%s] %10s  %s" % (
            "[要注意]" if item.caution else "",
            ALL_CATEGORIES[item.category].label,
            format_size(item.size), item.path))
    for path, reason in result.skipped:
        print("[スキップ] %s: %s" % (path, reason), file=sys.stderr)
    print("合計 %d 件, %s" % (len(result.items),
                            format_size(sum(i.size for i in result.items))))
    targets = [i for i in result.items
               if args.include_caution or not i.caution]
    if not args.delete or not targets:
        return 0
    if len(targets) < len(result.items):
        print("[要注意] の %d 件は残します（削除するには --include-caution）。"
              % (len(result.items) - len(targets)))

    action = "完全に削除（元に戻せません）" if args.permanent else "ごみ箱へ移動"
    try:
        answer = input("%d 件を%sします。よろしいですか？ [y/N]: "
                       % (len(targets), action))
    except EOFError:
        answer = ""
    if answer.strip().lower() != "y":
        print("中止しました。")
        return 1
    done, failed = delete(targets, root, args.permanent)
    for item, reason in failed:
        print("[失敗] %s: %s" % (item.path, reason), file=sys.stderr)
    print("%d 件を処理しました（失敗 %d 件）。" % (len(done), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
