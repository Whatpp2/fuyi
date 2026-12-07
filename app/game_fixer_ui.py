"""游戏全屏兼容性工具界面（只读：检测 + 给指引，不改游戏目录）。"""

import logging

from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
    QDialog,
)

from .game_fixer import GameFixer, GameInfo, auto_detect_game

log = logging.getLogger(__name__)


class GameFixerDialog(QWidget):
    """游戏列表 + 兼容性检测（所有按钮都不写游戏目录）。"""

    def __init__(self, fixer: GameFixer, parent=None):
        super().__init__(parent)
        self.fixer = fixer
        self.setWindowTitle("游戏全屏兼容性（只读检测）")
        self.resize(640, 520)
        self._setup_ui()
        self._refresh_list()

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        tip = QLabel(
            "贴字层只能在「窗口化 / 无边框窗口」可见；真独占全屏不支持（系统限制）。\n"
            "本工具只检测、不改游戏文件：请按「查看兼容性 / 指引」里的 3 步自己操作。"
        )
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#8ea0b8;")
        layout.addWidget(tip)

        # 添加行
        add_row = QHBoxLayout()
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("游戏名（可留空）")
        self._path_edit = QLineEdit()
        self._path_edit.setPlaceholderText("游戏 exe 路径")
        btn_browse = QPushButton("浏览…")
        btn_browse.clicked.connect(self._on_browse)
        btn_detect = QPushButton("检测前台")
        btn_detect.clicked.connect(self._on_detect)
        btn_add = QPushButton("添加到列表")
        btn_add.clicked.connect(self._on_add_game)
        add_row.addWidget(self._name_edit, 1)
        add_row.addWidget(self._path_edit, 2)
        add_row.addWidget(btn_browse)
        add_row.addWidget(btn_detect)
        add_row.addWidget(btn_add)
        layout.addLayout(add_row)

        # 列表
        self._list = QListWidget()
        self._list.itemSelectionChanged.connect(self._on_select)
        layout.addWidget(self._list, 1)

        # 按钮行
        btn_row = QHBoxLayout()
        self._btn_check = QPushButton("查看兼容性 / 指引")
        self._btn_check.clicked.connect(self._on_check)
        self._btn_remove = QPushButton("从列表移除")
        self._btn_remove.clicked.connect(self._on_remove)
        btn_row.addWidget(self._btn_check)
        btn_row.addWidget(self._btn_remove)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)

        # 日志
        self._log = QPlainTextEdit()
        self._log.setReadOnly(True)
        self._log.setFixedHeight(140)
        layout.addWidget(self._log)

    # ---------- 列表 ----------
    def _refresh_list(self):
        self._list.clear()
        for g in self.fixer.games:
            item = QListWidgetItem(f"{g.name}  ·  {g.path}")
            item.setData(0x0100, g.path)
            self._list.addItem(item)

    def _selected_game(self) -> GameInfo | None:
        items = self._list.selectedItems()
        if not items:
            return None
        path = items[0].data(0x0100)
        return next((g for g in self.fixer.games if g.path == path), None)

    def _on_select(self):
        g = self._selected_game()
        if g:
            self._append_log(f"选中：{g.name}（{g.path}）")

    # ---------- 添加 ----------
    def _on_browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择游戏 exe", "", "可执行文件 (*.exe)")
        if path:
            self._path_edit.setText(path)
            if not self._name_edit.text().strip():
                self._name_edit.setText(path.rsplit("\\", 1)[-1].rsplit(".", 1)[0])

    def _on_detect(self):
        got = auto_detect_game()
        if not got:
            QMessageBox.information(self, "提示", "没检测到前台窗口的游戏")
            return
        title, exe_path, api = got
        self._name_edit.setText(title)
        self._path_edit.setText(exe_path)
        self._append_log(f"检测到前台：{title}（{api}）")

    def _on_add_game(self):
        path = self._path_edit.text().strip()
        if not path:
            QMessageBox.warning(self, "提示", "请选择游戏 exe 路径")
            return
        name = self._name_edit.text().strip()
        if self.fixer.add_game(name, path):
            self._append_log(f"已添加：{name or path}")
            self._refresh_list()
        else:
            QMessageBox.information(self, "提示", "添加失败：路径不存在或已在列表中")

    # ---------- 检测 ----------
    def _on_check(self):
        g = self._selected_game()
        if not g:
            QMessageBox.information(self, "提示", "请先选择一个游戏")
            return
        text = self.fixer.guidance_text(g)
        self._append_log(text)
        QMessageBox.information(self, "全屏兼容性 / 操作指引", text)

    def _on_remove(self):
        g = self._selected_game()
        if not g:
            QMessageBox.information(self, "提示", "请先选择一个游戏")
            return
        if self.fixer.remove_game(g.path):
            self._append_log(f"已从列表移除：{g.name}")
            self._refresh_list()

    def _append_log(self, text: str):
        self._log.appendPlainText(text)
