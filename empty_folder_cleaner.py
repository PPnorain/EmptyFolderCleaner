# -*- coding: utf-8 -*-
"""Windows 便携版文件夹清理器：空文件夹、递归空文件夹、重复文件、照片。"""

import ctypes
import hashlib
import os
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from PySide6.QtCore import Qt, QThread, Signal, QUrl
from PySide6.QtGui import QBrush, QColor, QDesktopServices, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

APP_TITLE = "文件夹清理器（便携版）"
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FO_DELETE = 3
FOF_SILENT = 0x4
FOF_NOCONFIRMATION = 0x10
FOF_ALLOWUNDO = 0x40
FOF_NOERRORUI = 0x400
SAMPLE_SIZE = 256 * 1024  # 首 / 中 / 尾各采样 256 KB
SORT_VALUE_ROLE = Qt.ItemDataRole.UserRole + 10
PHOTO_EXTENSIONS = {
    ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".gif", ".bmp", ".webp",
    ".tif", ".tiff", ".heic", ".heif", ".avif",
    ".raw", ".dng", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2",
    ".pef", ".srw", ".x3f", ".3fr", ".fff", ".iiq", ".k25", ".mos", ".mrw",
}


def is_reparse_point(path):
    """跳过 junction / 符号链接 / 其他重解析点，避免递归循环和误删。"""
    try:
        attrs = ctypes.windll.kernel32.GetFileAttributesW(os.path.abspath(path))
    except Exception:
        return False
    return attrs != -1 and bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def is_empty_dir(path):
    """目录存在、可读取且没有任何子项（含隐藏文件）才认为是空目录。"""
    try:
        with os.scandir(path) as it:
            return next(it, None) is None
    except OSError:
        return False


def is_tree_empty(path):
    """目录及其所有子目录中完全没有文件；遇到无法读取项或重解析点则保守返回 False。"""
    if not os.path.isdir(path) or is_reparse_point(path):
        return False
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if is_reparse_point(entry.path):
                                return False
                            stack.append(entry.path)
                        else:
                            return False
                    except OSError:
                        return False
        except OSError:
            return False
    return True


def scan_folders(root, progress_callback=None):
    """扫描目录，返回 (普通空目录, 递归空目录, 错误, 已扫描数)。"""
    root = os.path.abspath(root)
    root_key = os.path.normcase(root)
    empties, errors = [], []
    stack = [root]
    order = []
    children = {}
    has_file = {}
    seen = set()

    while stack:
        current = stack.pop()
        key = os.path.normcase(os.path.abspath(current))
        if key in seen:
            continue
        seen.add(key)
        order.append(current)
        children[key] = []
        has_file[key] = False

        if progress_callback is not None and (len(order) == 1 or len(order) % 10 == 0):
            progress_callback(len(order), len(empties), current)

        try:
            with os.scandir(current) as it:
                entries = list(it)
        except OSError as exc:
            errors.append(f"{current}：{exc}")
            has_file[key] = True
            continue

        if not entries and key != root_key:
            empties.append(current)

        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    has_file[key] = True
                    continue
                if is_reparse_point(entry.path):
                    continue
                children[key].append(entry.path)
                stack.append(entry.path)
            except OSError as exc:
                has_file[key] = True
                errors.append(f"{entry.path}：{exc}")

    subtree_file = {}
    subtree_dir = {}
    for current in reversed(order):
        key = os.path.normcase(os.path.abspath(current))
        child_keys = [os.path.normcase(os.path.abspath(c)) for c in children[key]]
        subtree_file[key] = has_file[key] or any(subtree_file.get(k, True) for k in child_keys)
        subtree_dir[key] = bool(child_keys)

    candidates = [
        p for p in order
        if os.path.normcase(os.path.abspath(p)) != root_key
        and subtree_dir[os.path.normcase(os.path.abspath(p))]
        and not subtree_file[os.path.normcase(os.path.abspath(p))]
    ]
    candidate_keys = {os.path.normcase(os.path.abspath(p)) for p in candidates}
    recursive = [
        p for p in candidates
        if os.path.normcase(os.path.abspath(os.path.dirname(p))) not in candidate_keys
    ]

    empties.sort(key=lambda p: os.path.normcase(p))
    recursive.sort(key=lambda p: os.path.normcase(p))
    return empties, recursive, errors, len(order)


def sample_fingerprint(path, size):
    """读取首 / 中 / 尾三段内容生成指纹，避免为海量文件读取完整内容。"""
    digest = hashlib.blake2b(digest_size=16)
    with open(path, "rb") as handle:
        head = handle.read(SAMPLE_SIZE)
        digest.update(head)
        if size > len(head):
            middle_offset = max(len(head), (size - SAMPLE_SIZE) // 2)
            handle.seek(middle_offset)
            digest.update(handle.read(SAMPLE_SIZE))
            tail_offset = max(middle_offset + SAMPLE_SIZE, size - SAMPLE_SIZE)
            if tail_offset < size:
                handle.seek(tail_offset)
                digest.update(handle.read(SAMPLE_SIZE))
    return digest.hexdigest()


def scan_duplicates(root, progress_callback=None):
    """按大小+内容指纹查找重复文件；组内按修改时间从新到旧排序，保留最新。"""
    files, errors = [], 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not is_reparse_point(entry.path):
                                stack.append(entry.path)
                        else:
                            try:
                                stat = entry.stat(follow_symlinks=False)
                                files.append(
                                    (entry.path, stat.st_size, stat.st_mtime, stat.st_ctime)
                                )
                            except OSError:
                                errors += 1
                    except OSError:
                        errors += 1
        except OSError:
            errors += 1
        if progress_callback is not None:
            progress_callback(len(files), current)

    by_size = {}
    size_of, mtime_of, ctime_of = {}, {}, {}
    for path, size, mtime, ctime in files:
        by_size.setdefault(size, []).append(path)
        size_of[path] = size
        mtime_of[path] = mtime
        ctime_of[path] = ctime
    candidates = [p for group in by_size.values() if len(group) > 1 for p in group]

    by_fingerprint = {}
    workers = min(8, (os.cpu_count() or 2))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(sample_fingerprint, p, size_of[p]): p for p in candidates}
        for index, future in enumerate(as_completed(futures), 1):
            path = futures[future]
            try:
                fingerprint = future.result()
            except OSError:
                errors += 1
                continue
            by_fingerprint.setdefault((size_of[path], fingerprint), []).append(path)
            if progress_callback is not None:
                progress_callback(len(files) + index, path)

    groups = []
    for key, paths in by_fingerprint.items():
        if len(paths) < 2:
            continue
        ordered = sorted(
            paths,
            key=lambda p: (-mtime_of[p], -ctime_of[p], os.path.normcase(p)),
        )
        groups.append({
            "size": key[0],
            "files": ordered,
            "mtimes": {p: mtime_of[p] for p in ordered},
        })
    groups.sort(
        key=lambda g: (-g["size"] * (len(g["files"]) - 1), os.path.normcase(g["files"][0]))
    )
    return groups, errors


def scan_photos(root, progress_callback=None):
    """按常见图片扩展名递归收集照片，返回 (照片信息列表, 错误数)。"""
    photos, errors = [], 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not is_reparse_point(entry.path):
                                stack.append(entry.path)
                        else:
                            ext = os.path.splitext(entry.name)[1].lower()
                            if ext in PHOTO_EXTENSIONS:
                                stat = entry.stat(follow_symlinks=False)
                                photos.append({
                                    "path": entry.path,
                                    "name": entry.name,
                                    "format": ext.lstrip(".").upper(),
                                    "size": stat.st_size,
                                    "mtime": stat.st_mtime,
                                })
                    except OSError:
                        errors += 1
        except OSError:
            errors += 1
        if progress_callback is not None:
            progress_callback(len(photos), current)
    photos.sort(key=lambda item: os.path.normcase(item["path"]))
    return photos, errors


def format_size(size):
    """自动选择 B / KB / MB / GB / TB / PB，避免大数值显示为原始字节。"""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(value) < 1024 or unit == "PB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} PB"


def format_timestamp(timestamp):
    """把文件时间戳格式化为本地时间字符串。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(timestamp))
    except (OSError, OverflowError, ValueError, TypeError):
        return ""


def format_duration(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} 分 {sec} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


class SortableTableItem(QTableWidgetItem):
    """支持按隐藏数值排序的表格单元（显示文本仍保持智能单位）。"""

    def __lt__(self, other):
        left = self.data(SORT_VALUE_ROLE)
        right = other.data(SORT_VALUE_ROLE)
        if isinstance(left, (int, float)) and isinstance(right, (int, float)):
            return left < right
        return self.text() < other.text()


class SortableTreeItem(QTreeWidgetItem):
    sort_column = 0

    def __lt__(self, other):
        column = SortableTreeItem.sort_column
        left = self.data(column, SORT_VALUE_ROLE)
        right = other.data(column, SORT_VALUE_ROLE)
        if isinstance(left, (int, float)) and isinstance(right, (int, float)):
            return left < right
        return self.text(column) < other.text(column)


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("wFunc", ctypes.c_uint),
        ("pFrom", ctypes.c_wchar_p),
        ("pTo", ctypes.c_wchar_p),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", ctypes.c_int),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", ctypes.c_wchar_p),
    ]


def move_to_recycle_bin(paths):
    """通过 Windows Shell 将一个或多个项目移入回收站；成功返回 True。"""
    if isinstance(paths, (str, bytes, os.PathLike)):
        paths = [paths]
    paths = [os.path.abspath(p) for p in paths]
    if not paths:
        return True

    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = "\0".join(paths) + "\0"
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return result == 0 and not op.fAnyOperationsAborted


def open_in_explorer_selected(path):
    """打开 path 所在文件夹，并在资源管理器中选中 path；成功返回 True。"""
    path = os.path.abspath(path)
    try:
        result = ctypes.windll.shell32.ShellExecuteW(
            None, "open", "explorer.exe", f'/select,"{path}"', None, 1
        )
        return result > 32
    except Exception:
        return False


class ScanWorker(QThread):
    progress = Signal(int, int, str)
    finished_result = Signal(list, list, list, int)

    def __init__(self, root, parent=None):
        super().__init__(parent)
        self.root = root

    def run(self):
        empties, recursive, errors, scanned = scan_folders(
            self.root,
            progress_callback=lambda done, found, path: self.progress.emit(done, found, path),
        )
        self.finished_result.emit(empties, recursive, errors, scanned)


class DuplicateScanWorker(QThread):
    progress = Signal(int, str)
    # 用 str 传递 wasted 文本，避免 Qt int(32 位) 对大字节数溢出成负数
    finished_result = Signal(list, int, int, str)

    def __init__(self, root, parent=None):
        super().__init__(parent)
        self.root = root

    def run(self):
        groups, errors = scan_duplicates(
            self.root,
            progress_callback=lambda done, path: self.progress.emit(done, path),
        )
        file_count = sum(len(g["files"]) for g in groups)
        wasted = sum(g["size"] * (len(g["files"]) - 1) for g in groups)
        self.finished_result.emit(groups, len(groups), file_count, format_size(wasted))


class PhotoScanWorker(QThread):
    progress = Signal(int, str)
    finished_result = Signal(list, int, str)

    def __init__(self, root, parent=None):
        super().__init__(parent)
        self.root = root

    def run(self):
        photos, errors = scan_photos(
            self.root,
            progress_callback=lambda found, path: self.progress.emit(found, path),
        )
        total_size = sum(item["size"] for item in photos)
        self.finished_result.emit(photos, errors, format_size(total_size))


class DeleteWorker(QThread):
    progress = Signal(int, int, str)
    finished_result = Signal(int, list, list)

    BATCH_SIZE = 20

    def __init__(self, paths, mode="recycle", kind="dir", tree_only=False, parent=None):
        super().__init__(parent)
        self.paths = list(paths)
        self.mode = mode
        self.kind = kind
        self.tree_only = tree_only
        self.deleted = 0
        self.failed = []
        self.skipped = []

    def _still_valid(self, path):
        if self.kind == "file":
            return os.path.isfile(path)
        if self.tree_only:
            return is_tree_empty(path)
        return is_empty_dir(path)

    def _delete_one(self, path):
        if self.mode == "permanent":
            if self.kind == "file":
                os.remove(path)
            else:
                shutil.rmtree(path)
        elif not move_to_recycle_bin(path):
            raise OSError("无法移入回收站")

    def run(self):
        com_initialized = False
        try:
            hr = ctypes.windll.ole32.CoInitializeEx(None, 0x2)
            com_initialized = hr >= 0
        except Exception:
            pass

        total = len(self.paths)
        processed = 0
        try:
            for start in range(0, total, self.BATCH_SIZE):
                chunk = self.paths[start : start + self.BATCH_SIZE]
                valid = []
                for path in chunk:
                    if self._still_valid(path):
                        valid.append(path)
                    else:
                        self.skipped.append(path)

                if valid:
                    batch_ok = self.mode == "recycle" and move_to_recycle_bin(valid)
                    if batch_ok:
                        self.deleted += len(valid)
                    else:
                        for path in valid:
                            try:
                                if not self._still_valid(path):
                                    self.skipped.append(path)
                                    continue
                                self._delete_one(path)
                                self.deleted += 1
                            except Exception:
                                self.failed.append(path)

                processed += len(chunk)
                self.progress.emit(processed, total, chunk[-1])
        finally:
            if com_initialized:
                try:
                    ctypes.windll.ole32.CoUninitialize()
                except Exception:
                    pass

        self.finished_result.emit(self.deleted, self.failed, self.skipped)


class MainWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.empty_dirs = []
        self.recursive_dirs = []
        self.duplicate_files = []
        self.duplicate_first_indices = set()
        self.photos = []
        self.photo_paths = []
        self.worker = None
        self.dup_worker = None
        self.photo_worker = None
        self.delete_worker = None
        self.current_delete_mode = "recycle"
        self.current_delete_kind = "dir"
        self.current_delete_tree_only = False
        self.current_delete_source_tab = 0
        self.delete_deleted_total = 0
        self.delete_skipped = []
        self.dup_sort_column = -1
        self.dup_sort_orders = {}
        self.op_start_time = time.monotonic()
        self.setWindowTitle(APP_TITLE)
        self.setMinimumSize(1080, 680)
        self.setFont(QFont("Microsoft YaHei UI", 10))
        self._build_ui()

    def _make_table(self, headers, fixed_widths=None):
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        header = table.horizontalHeader()
        fixed_widths = fixed_widths or {}
        for index in range(len(headers)):
            if index in fixed_widths:
                header.setSectionResizeMode(index, QHeaderView.ResizeMode.Fixed)
                table.setColumnWidth(index, fixed_widths[index])
            else:
                header.setSectionResizeMode(index, QHeaderView.ResizeMode.Stretch)
        table.setSortingEnabled(True)
        return table

    def _make_tree(self, headers, fixed_widths=None):
        tree = QTreeWidget()
        tree.setColumnCount(len(headers))
        tree.setHeaderLabels(headers)
        tree.setRootIsDecorated(True)
        tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        header = tree.header()
        fixed_widths = fixed_widths or {}
        for index in range(len(headers)):
            if index in fixed_widths:
                header.setSectionResizeMode(index, QHeaderView.ResizeMode.Fixed)
            else:
                header.setSectionResizeMode(index, QHeaderView.ResizeMode.Stretch)
        for column, width in fixed_widths.items():
            tree.setColumnWidth(column, width)
        tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        tree.customContextMenuRequested.connect(self.on_tree_context_menu)
        tree.header().sectionClicked.connect(self.on_duplicate_sort)
        return tree

    def _build_ui(self):
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(18, 16, 18, 16)
        root_layout.setSpacing(10)

        title = QLabel(APP_TITLE)
        title.setStyleSheet("font-size: 18px; font-weight: 600;")
        root_layout.addWidget(title)

        hint = QLabel(
            "扫描只读取内容；删除优先移入回收站。重复文件按大小与内容采样指纹判定，"
            "每组保留修改时间最新的文件。"
        )
        hint.setStyleSheet("color: #555;")
        root_layout.addWidget(hint)

        path_row = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("请输入或选择要扫描的文件夹路径，例如 D:\\我的资料")
        self.browse_btn = QPushButton("浏览…")
        self.scan_btn = QPushButton("扫描空文件夹")
        self.dup_scan_btn = QPushButton("扫描重复文件")
        self.photo_scan_btn = QPushButton("扫描照片")
        self.scan_btn.setDefault(True)
        self.browse_btn.clicked.connect(self.choose_folder)
        self.scan_btn.clicked.connect(self.start_scan)
        self.dup_scan_btn.clicked.connect(self.start_duplicate_scan)
        self.photo_scan_btn.clicked.connect(self.start_photo_scan)
        path_row.addWidget(self.path_edit, 1)
        path_row.addWidget(self.browse_btn)
        path_row.addWidget(self.scan_btn)
        path_row.addWidget(self.dup_scan_btn)
        path_row.addWidget(self.photo_scan_btn)
        root_layout.addLayout(path_row)

        self.tabs = QTabWidget()
        self.table_empty = self._make_table(
            ["选择", "普通空文件夹路径", "层级"], {0: 70, 2: 60}
        )
        self.table_recursive = self._make_table(
            ["选择", "递归空文件夹路径（子树无文件）", "层级"], {0: 70, 2: 60}
        )
        self.tree_duplicates = self._make_tree(
            ["选择", "组", "文件名", "大小", "修改时间", "完整路径"],
            {0: 70, 1: 60, 3: 90, 4: 140},
        )
        self.table_photos = self._make_table(
            ["选择", "文件名", "格式", "大小", "修改时间", "完整路径"],
            {0: 70, 2: 70, 3: 90, 4: 140},
        )
        for table in (self.table_empty, self.table_recursive, self.table_photos):
            table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            table.customContextMenuRequested.connect(self.on_table_context_menu)
        self.tabs.addTab(self.table_empty, "普通空文件夹")
        self.tabs.addTab(self.table_recursive, "递归空文件夹")
        self.tabs.addTab(self.tree_duplicates, "重复文件")
        self.tabs.addTab(self.table_photos, "照片")
        self.tabs.currentChanged.connect(self._update_button_labels)
        root_layout.addWidget(self.tabs, 1)

        button_row = QHBoxLayout()
        self.all_btn = QPushButton("全选")
        self.none_btn = QPushButton("全不选")
        self.delete_all_btn = QPushButton("删除本类全部")
        self.delete_btn = QPushButton("删除选中项")
        self.delete_btn.setStyleSheet(
            "background: #c0392b; color: white; font-weight: 600; padding: 6px 14px;"
        )
        self.all_btn.clicked.connect(lambda: self.select_all(True))
        self.none_btn.clicked.connect(lambda: self.select_all(False))
        self.delete_all_btn.clicked.connect(self.delete_all_current)
        self.delete_btn.clicked.connect(self.delete_selected)
        button_row.addWidget(self.all_btn)
        button_row.addWidget(self.none_btn)
        button_row.addWidget(self.delete_all_btn)
        button_row.addStretch(1)
        button_row.addWidget(self.delete_btn)
        root_layout.addLayout(button_row)

        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setVisible(False)
        root_layout.addWidget(self.progress_bar)

        self.progress_label = QLabel()
        self.progress_label.setStyleSheet("color: #444;")
        self.progress_label.setVisible(False)
        root_layout.addWidget(self.progress_label)

        self.status_label = QLabel("尚未扫描。")
        self.status_label.setStyleSheet("color: #444;")
        root_layout.addWidget(self.status_label)
        self._update_button_labels()

    @staticmethod
    def _elide(text, limit=100):
        return text if len(text) <= limit else "…" + text[-limit + 1 :]

    def _update_button_labels(self):
        tab = self.tabs.currentIndex()
        if tab == 2:
            self.all_btn.setText("选重复项（保留每组第一个）")
            self.delete_all_btn.setText("删除全部重复项")
        elif tab == 3:
            self.all_btn.setText("全选照片")
            self.delete_all_btn.setText("删除全部照片")
        else:
            self.all_btn.setText("全选")
            self.delete_all_btn.setText("删除本类全部")

    def current_widget(self):
        return [
            self.table_empty, self.table_recursive, self.tree_duplicates, self.table_photos,
        ][self.tabs.currentIndex()]

    def current_paths(self):
        return [
            self.empty_dirs, self.recursive_dirs, self.duplicate_files, self.photo_paths,
        ][self.tabs.currentIndex()]

    def smart_paths(self, tab):
        """返回默认应被操作的路径；重复文件保留每组第一个。"""
        if tab == 2:
            return [
                p for i, p in enumerate(self.duplicate_files)
                if i not in self.duplicate_first_indices
            ]
        if tab == 0:
            return list(self.empty_dirs)
        if tab == 3:
            return list(self.photo_paths)
        return list(self.recursive_dirs)

    def choose_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self, "选择要扫描的文件夹", self.path_edit.text() or os.path.expanduser("~")
        )
        if folder:
            self.path_edit.setText(os.path.abspath(folder))

    def _resolved_root(self):
        return os.path.abspath(self.path_edit.text().strip().strip('"'))

    def _begin_operation(self, status_text):
        self.op_start_time = time.monotonic()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(True)
        self.progress_label.setVisible(True)
        self.progress_label.setText(status_text)
        self.status_label.setText("正在处理，请稍候…")
        self._set_busy(True)

    def _end_operation(self):
        self.progress_bar.setVisible(False)
        self.progress_label.setVisible(False)
        self._set_busy(False)

    def _elapsed_text(self):
        return format_duration(time.monotonic() - self.op_start_time)

    def start_scan(self):
        if (self.worker is not None and self.worker.isRunning()) or (
            self.dup_worker is not None and self.dup_worker.isRunning()
        ) or (self.photo_worker is not None and self.photo_worker.isRunning()) or (
            self.delete_worker is not None and self.delete_worker.isRunning()
        ):
            return
        root = self._resolved_root()
        if not os.path.isdir(root):
            QMessageBox.warning(self, APP_TITLE, "请输入一个有效的文件夹路径。")
            return

        for widget in (
            self.table_empty, self.table_recursive, self.tree_duplicates, self.table_photos,
        ):
            if isinstance(widget, QTreeWidget):
                widget.clear()
            else:
                widget.setRowCount(0)
        self.empty_dirs, self.recursive_dirs, self.duplicate_files = [], [], []
        self.duplicate_first_indices = set()
        self.photos, self.photo_paths = [], []
        self._begin_operation(f"正在扫描：{self._elide(root)}")
        self.worker = ScanWorker(root, self)
        self.worker.progress.connect(self.on_scan_progress)
        self.worker.finished_result.connect(self.on_scan_finished)
        self.worker.finished.connect(lambda: self._set_busy(False))
        self.worker.start()

    def on_scan_progress(self, scanned, found, current_path):
        self.progress_label.setText(
            f"正在扫描：{self._elide(current_path)}"
            f"（已查看 {scanned} 个文件夹，找到 {found} 个普通空文件夹）"
        )

    def _fill_dir_table(self, table, paths, root):
        table.setSortingEnabled(False)
        for path in paths:
            row = table.rowCount()
            table.insertRow(row)
            check_item = SortableTableItem()
            check_item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            check_item.setCheckState(Qt.CheckState.Unchecked)
            table.setItem(row, 0, check_item)

            path_item = SortableTableItem(path)
            path_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            path_item.setData(Qt.ItemDataRole.UserRole, path)
            table.setItem(row, 1, path_item)

            try:
                depth = len(os.path.relpath(path, root).split(os.sep))
            except ValueError:
                depth = 0
            depth_item = SortableTableItem(str(depth))
            depth_item.setData(SORT_VALUE_ROLE, depth)
            depth_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            table.setItem(row, 2, depth_item)
        table.setSortingEnabled(True)

    def on_scan_finished(self, empties, recursive, errors, scanned):
        self.empty_dirs, self.recursive_dirs = empties, recursive
        root = self._resolved_root()
        self._fill_dir_table(self.table_empty, empties, root)
        self._fill_dir_table(self.table_recursive, recursive, root)

        message = (
            f"扫描完成：共查看 {scanned} 个文件夹，"
            f"普通空文件夹 {len(empties)} 个，递归空文件夹 {len(recursive)} 个。"
        )
        if errors:
            message += f"其中 {len(errors)} 项无法访问，已跳过。"
        message += f" 用时 {self._elapsed_text()}。"
        self.status_label.setText(message)
        self._end_operation()

    def start_duplicate_scan(self):
        if (self.dup_worker is not None and self.dup_worker.isRunning()) or (
            self.worker is not None and self.worker.isRunning()
        ) or (self.photo_worker is not None and self.photo_worker.isRunning()) or (
            self.delete_worker is not None and self.delete_worker.isRunning()
        ):
            return
        root = self._resolved_root()
        if not os.path.isdir(root):
            QMessageBox.warning(self, APP_TITLE, "请输入一个有效的文件夹路径。")
            return

        self.tree_duplicates.clear()
        self.duplicate_files = []
        self.duplicate_first_indices = set()
        self.tabs.setCurrentIndex(2)
        self._begin_operation(f"正在扫描重复文件：{self._elide(root)}")
        self.dup_worker = DuplicateScanWorker(root, self)
        self.dup_worker.progress.connect(self.on_duplicate_progress)
        self.dup_worker.finished_result.connect(self.on_duplicate_finished)
        self.dup_worker.finished.connect(lambda: self._set_busy(False))
        self.dup_worker.start()

    def on_duplicate_progress(self, done, current_path):
        self.progress_label.setText(
            f"正在分析文件：已处理 {done} 项（当前：{self._elide(current_path)}）"
        )

    def on_duplicate_finished(self, groups, group_count, file_count, wasted_text):
        self.tree_duplicates.clear()
        self.duplicate_files = []
        self.duplicate_first_indices = set()

        for group_index, group in enumerate(groups, 1):
            size = group["size"]
            count = len(group["files"])
            parent = SortableTreeItem()
            parent.setText(0, "")
            parent.setText(1, str(group_index))
            parent.setData(1, SORT_VALUE_ROLE, group_index)
            parent.setText(2, f"第 {group_index} 组 · {count} 个文件")
            parent.setText(3, format_size(size))
            parent.setData(3, SORT_VALUE_ROLE, size)
            parent.setText(4, "")
            parent.setText(5, f"可节省 {format_size(size * (count - 1))}")
            parent.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.tree_duplicates.addTopLevelItem(parent)

            mtimes = group.get("mtimes", {})
            for position, path in enumerate(group["files"]):
                child = SortableTreeItem(parent)
                child.setFlags(
                    Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsUserCheckable
                    | Qt.ItemFlag.ItemIsSelectable
                )
                child.setCheckState(0, Qt.CheckState.Unchecked)
                # “组”列只显示组号；保留标记放到文件名列，避免与文件名挤在一起
                child.setText(1, "")
                name = os.path.basename(path)
                if position == 0:
                    child.setText(2, f"保留最新 · {name}")
                    child.setForeground(2, QBrush(QColor("#2e7d32")))
                else:
                    child.setText(2, name)
                child.setText(3, format_size(size))
                child.setData(3, SORT_VALUE_ROLE, size)
                mtime = mtimes.get(path, 0)
                child.setText(4, format_timestamp(mtime))
                child.setData(4, SORT_VALUE_ROLE, mtime)
                child.setText(5, path)
                child.setData(5, Qt.ItemDataRole.UserRole, path)
                self.duplicate_files.append(path)
                if position == 0:
                    self.duplicate_first_indices.add(len(self.duplicate_files) - 1)
            parent.setExpanded(False)

        message = (
            f"重复文件扫描完成：发现 {group_count} 组共 {file_count} 个文件，"
            f"若每组保留一个，约可节省 {wasted_text}。"
            f" 用时 {self._elapsed_text()}。"
        )
        self.status_label.setText(message)
        self._end_operation()

    def _set_busy(self, busy):
        for widget in (
            self.scan_btn, self.dup_scan_btn, self.photo_scan_btn, self.browse_btn,
            self.all_btn, self.none_btn, self.delete_all_btn, self.delete_btn,
        ):
            widget.setEnabled(not busy)

    def select_all(self, checked):
        widget = self.current_widget()
        widget.setUpdatesEnabled(False)
        try:
            if isinstance(widget, QTreeWidget):
                for group_index in range(widget.topLevelItemCount()):
                    group = widget.topLevelItem(group_index)
                    for child_index in range(group.childCount()):
                        if checked and child_index == 0:
                            continue
                        group.child(child_index).setCheckState(
                            0, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
                        )
            else:
                state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
                for row in range(widget.rowCount()):
                    item = widget.item(row, 0)
                    if item is not None:
                        item.setCheckState(state)
        finally:
            widget.setUpdatesEnabled(True)

    def gather_checked_paths(self):
        widget = self.current_widget()
        if isinstance(widget, QTreeWidget):
            paths = []
            for group_index in range(widget.topLevelItemCount()):
                group = widget.topLevelItem(group_index)
                for child_index in range(group.childCount()):
                    child = group.child(child_index)
                    if child.checkState(0) == Qt.CheckState.Checked:
                        paths.append(child.data(5, Qt.ItemDataRole.UserRole))
            return paths
        table = widget
        path_column = 5 if table is self.table_photos else 1
        selected = []
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            if item is None or item.checkState() != Qt.CheckState.Checked:
                continue
            path_item = table.item(row, path_column)
            if path_item is not None:
                path = path_item.data(Qt.ItemDataRole.UserRole)
                if path:
                    selected.append(path)
        return selected

    def delete_all_current(self):
        tab = self.tabs.currentIndex()
        self._delete_paths(self.smart_paths(tab), tab)

    def delete_selected(self):
        if self.delete_worker is not None and self.delete_worker.isRunning():
            return
        if (self.worker is not None and self.worker.isRunning()) or (
            self.dup_worker is not None and self.dup_worker.isRunning()
        ):
            return
        self._delete_paths(self.gather_checked_paths(), self.tabs.currentIndex())

    def _delete_paths(self, selected, tab):
        if self.delete_worker is not None and self.delete_worker.isRunning():
            return
        if not selected:
            QMessageBox.information(self, APP_TITLE, "没有可删除的项目。")
            return

        kind = "file" if tab in (2, 3) else "dir"
        tree_only = tab == 1
        if kind == "file":
            valid = [p for p in selected if os.path.isfile(p)]
            action = "照片" if tab == 3 else "重复文件"
        elif tree_only:
            valid = [p for p in selected if is_tree_empty(p)]
            action = "递归空文件夹及其下全部空子目录"
        else:
            valid = [p for p in selected if is_empty_dir(p)]
            action = "空文件夹"

        if not valid:
            QMessageBox.warning(
                self, APP_TITLE, "所选项目已不存在或内容发生变化，未执行删除。"
            )
            return

        preview = "\n".join(valid[:10])
        if len(valid) > 10:
            preview += f"\n…… 以及另外 {len(valid) - 10} 项。"
        message = (
            "⚠️ 此操作非常危险，可能导致不可逆的数据丢失！\n\n"
            f"即将把 {len(valid)} 个{action}移入回收站（可从回收站恢复）：\n{preview}"
        )
        if tree_only:
            message += "\n\n删除前会再次检查这些目录的子树中确实没有文件。"

        confirm_box = QMessageBox(
            QMessageBox.Icon.Warning,
            "确认删除",
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            self,
        )
        confirm_box.setDefaultButton(QMessageBox.StandardButton.No)
        if len(valid) <= 200:
            confirm_box.setDetailedText("\n".join(valid))
        else:
            handle = tempfile.NamedTemporaryFile(
                delete=False, suffix=".txt", mode="w", encoding="utf-8"
            )
            handle.write("\n".join(valid))
            handle.close()
            message += f"\n\n完整清单（{len(valid)} 项）已保存到：\n{handle.name}"
            confirm_box.setText(message)
        if confirm_box.exec() != QMessageBox.StandardButton.Yes:
            return

        self.delete_deleted_total = 0
        self.delete_skipped = []
        self.op_start_time = time.monotonic()
        self.start_delete(valid, "recycle", kind, tree_only, tab)

    def start_delete(self, paths, mode, kind, tree_only, source_tab):
        total = len(paths)
        if total == 0:
            return
        self.current_delete_mode = mode
        self.current_delete_kind = kind
        self.current_delete_tree_only = tree_only
        self.current_delete_source_tab = source_tab
        self.progress_bar.setRange(0, total)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(True)
        self.progress_label.setVisible(True)
        self.progress_label.setText(f"准备删除（0/{total}）：{self._elide(paths[0])}")
        self.status_label.setText("正在删除，请稍候…界面会实时显示当前进度。")
        self._set_busy(True)

        self.delete_worker = DeleteWorker(
            paths, mode=mode, kind=kind, tree_only=tree_only, parent=self
        )
        self.delete_worker.progress.connect(self.on_delete_progress)
        self.delete_worker.finished_result.connect(self.on_delete_finished)
        self.delete_worker.start()

    def on_delete_progress(self, done, total, current_path):
        self.progress_bar.setValue(done)
        self.progress_label.setText(
            f"正在删除（{done}/{total}）：{self._elide(current_path)}"
        )

    def on_delete_finished(self, deleted, failed, skipped):
        self.delete_deleted_total += deleted
        self.delete_skipped.extend(skipped)
        self.progress_bar.setVisible(False)
        self.progress_label.setVisible(False)
        self._set_busy(False)

        if self.current_delete_mode == "recycle" and failed:
            fail_box = QMessageBox(
                QMessageBox.Icon.Warning,
                "部分项目移入回收站失败",
                "⚠️ 此操作非常危险，可能导致不可逆的数据丢失！\n\n"
                f"以下 {len(failed)} 项无法移入回收站：\n" + "\n".join(failed[:10]) +
                "\n\n是否改为永久删除？此操作不可恢复。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                self,
            )
            fail_box.setDefaultButton(QMessageBox.StandardButton.No)
            if len(failed) <= 200:
                fail_box.setDetailedText("\n".join(failed))
            if fail_box.exec() == QMessageBox.StandardButton.Yes:
                self.start_delete(
                    failed, "permanent", self.current_delete_kind,
                    self.current_delete_tree_only, self.current_delete_source_tab,
                )
                return

        unit = "个文件" if self.current_delete_kind == "file" else "个文件夹"
        summary = (
            f"操作完成：已删除 {self.delete_deleted_total} {unit}，"
            f"失败 {len(failed)} 项，跳过 {len(self.delete_skipped)} 项。"
            f" 用时 {self._elapsed_text()}。"
        )
        QMessageBox.information(self, APP_TITLE, summary)
        self.status_label.setText(summary)
        if self.current_delete_source_tab == 2:
            self.start_duplicate_scan()
        elif self.current_delete_source_tab == 3:
            self.start_photo_scan()
        else:
            self.start_scan()

    def start_photo_scan(self):
        if (self.photo_worker is not None and self.photo_worker.isRunning()) or (
            self.worker is not None and self.worker.isRunning()
        ) or (self.dup_worker is not None and self.dup_worker.isRunning()) or (
            self.delete_worker is not None and self.delete_worker.isRunning()
        ):
            return
        root = self._resolved_root()
        if not os.path.isdir(root):
            QMessageBox.warning(self, APP_TITLE, "请输入一个有效的文件夹路径。")
            return

        self.table_photos.setRowCount(0)
        self.photos, self.photo_paths = [], []
        self.tabs.setCurrentIndex(3)
        self._begin_operation(f"正在查找照片：{self._elide(root)}")
        self.photo_worker = PhotoScanWorker(root, self)
        self.photo_worker.progress.connect(self.on_photo_progress)
        self.photo_worker.finished_result.connect(self.on_photo_finished)
        self.photo_worker.finished.connect(lambda: self._set_busy(False))
        self.photo_worker.start()

    def on_photo_progress(self, found, current_path):
        self.progress_label.setText(
            f"正在查找照片：找到 {found} 张（当前：{self._elide(current_path)}）"
        )

    def on_photo_finished(self, photos, errors, total_size_text):
        self.photos = photos
        self.photo_paths = [item["path"] for item in photos]
        table = self.table_photos
        table.setSortingEnabled(False)
        for item in photos:
            row = table.rowCount()
            table.insertRow(row)
            check_item = SortableTableItem()
            check_item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            check_item.setCheckState(Qt.CheckState.Unchecked)
            table.setItem(row, 0, check_item)

            name_item = SortableTableItem(item["name"])
            name_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            table.setItem(row, 1, name_item)

            format_item = SortableTableItem(item["format"])
            format_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            table.setItem(row, 2, format_item)

            size_item = SortableTableItem(format_size(item["size"]))
            size_item.setData(SORT_VALUE_ROLE, item["size"])
            size_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            table.setItem(row, 3, size_item)

            time_item = SortableTableItem(format_timestamp(item["mtime"]))
            time_item.setData(SORT_VALUE_ROLE, item.get("mtime", 0))
            time_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            table.setItem(row, 4, time_item)

            path_item = SortableTableItem(item["path"])
            path_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            path_item.setData(Qt.ItemDataRole.UserRole, item["path"])
            table.setItem(row, 5, path_item)
        table.setSortingEnabled(True)

        message = f"照片扫描完成：找到 {len(photos)} 张照片，共 {total_size_text}。"
        if errors:
            message += f"其中 {errors} 项无法访问，已跳过。"
        message += f" 用时 {self._elapsed_text()}。"
        self.status_label.setText(message)
        self._end_operation()

    def on_duplicate_sort(self, column):
        """点击重复文件树表头排序；同一列再次点击切换升/降序。"""
        if self.dup_sort_column == column:
            current = self.dup_sort_orders.get(column, Qt.SortOrder.AscendingOrder)
            order = (
                Qt.SortOrder.DescendingOrder
                if current == Qt.SortOrder.AscendingOrder
                else Qt.SortOrder.AscendingOrder
            )
        else:
            order = Qt.SortOrder.AscendingOrder
            self.dup_sort_column = column
        self.dup_sort_orders[column] = order
        SortableTreeItem.sort_column = column
        self.tree_duplicates.sortItems(column, order)
        self.tree_duplicates.header().setSortIndicator(column, order)

    @staticmethod
    def _open_containing_folder(path):
        """优先在资源管理器中选中该项；失败则退回普通打开文件夹。"""
        if not open_in_explorer_selected(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path)))

    def on_table_context_menu(self, position):
        table = self.sender()
        if not isinstance(table, QTableWidget):
            widget = self.current_widget()
            table = widget if isinstance(widget, QTableWidget) else None
        if table is None:
            return
        item = table.itemAt(position)
        if item is None:
            return
        row = item.row()
        path_item = table.item(row, 5) if table is self.table_photos else table.item(row, 1)
        if path_item is None:
            return
        path = path_item.data(Qt.ItemDataRole.UserRole) or path_item.text()
        if not path:
            return
        menu = QMenu(self)
        open_folder = menu.addAction("打开所在文件夹")
        open_file = menu.addAction("打开此项目")
        action = menu.exec(table.viewport().mapToGlobal(position))
        if action == open_folder:
            self._open_containing_folder(path)
        elif action == open_file:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def on_tree_context_menu(self, position):
        item = self.tree_duplicates.itemAt(position)
        if item is None or item.parent() is None:
            return
        path = item.data(5, Qt.ItemDataRole.UserRole)
        if not path:
            return
        menu = QMenu(self)
        open_folder = menu.addAction("打开所在文件夹")
        open_file = menu.addAction("打开文件")
        action = menu.exec(self.tree_duplicates.viewport().mapToGlobal(position))
        if action == open_folder:
            self._open_containing_folder(path)
        elif action == open_file:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
