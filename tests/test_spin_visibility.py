"""数字框可见性回归测试。

部分 Qt 版本或样式组合下，对数字框应用 QSS 并隐藏箭头会压窄内层编辑区。
这些测试验证软件使用的助手能让数字正常显示，包括窗口缩放和重新应用样式。

修法见 :mod:`icomm.ui.spin`：别自己调 ``setButtonSymbols``，用 :func:`no_arrows`。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import pathlib
import runpy
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import (  # noqa: E402
    QAbstractSpinBox,
    QApplication,
    QDoubleSpinBox,
    QSpinBox,
)

from icomm.ui import qtboot, theme  # noqa: E402
from icomm.ui.spin import no_arrows  # noqa: E402

_app: QApplication | None = None


def setUpModule() -> None:
    global _app
    qtboot.prepare_qt()
    _app = QApplication.instance() or QApplication([])
    _app.setStyleSheet(theme.STYLESHEET)


class SpinFieldWidthTest(unittest.TestCase):
    def _box(self, width: int = 318, use_helper: bool = True, decimals: int = 3):
        box = QDoubleSpinBox()
        box.setRange(-1e12, 1e12)
        box.setDecimals(decimals)
        box.setValue(12.5)
        box.setSuffix(" V")
        if use_helper:
            no_arrows(box)
        box.resize(width, 32)
        box.show()
        _app.processEvents()
        self.addCleanup(box.deleteLater)
        return box

    def test_helper_sets_no_buttons(self) -> None:
        box = self._box()
        self.assertEqual(
            box.buttonSymbols(), QAbstractSpinBox.ButtonSymbols.NoButtons
        )

    def test_helper_returns_same_widget(self) -> None:
        """顺手返回原控件，方便链式写法。"""
        box = QSpinBox()
        self.assertIs(no_arrows(box), box)

    def test_inner_edit_keeps_full_width(self) -> None:
        """核心回归：内层编辑区不能塌成 1px，否则数字整个看不见。"""
        box = self._box(318)
        inner = box.lineEdit()
        self.assertIsNotNone(inner)
        self.assertGreater(inner.width(), 0.8 * box.width(), "内层编辑区被压塌了")

    def test_inner_edit_grows_wider(self) -> None:
        box = self._box(500)
        self.assertGreater(box.lineEdit().width(), 400)

    def test_inner_edit_tracks_resize(self) -> None:
        """对话框拉伸/压缩后仍要跟得上。"""
        box = self._box(400)
        box.resize(220, 32)
        _app.processEvents()
        self.assertGreater(box.lineEdit().width(), 0.8 * box.width())

    def test_background_module_load_keeps_resize_filter_on_gui_thread(self) -> None:
        # 测试进程已在主线程导入 spin。单独执行一次模块，复现启动线程首次加载。
        source = pathlib.Path(__file__).resolve().parents[1] / "icomm" / "ui" / "spin.py"
        with ThreadPoolExecutor(1) as loader:
            helper = loader.submit(runpy.run_path, str(source)).result()["no_arrows"]
        box = QSpinBox()
        self.addCleanup(box.deleteLater)
        box.resize(100, 32)
        helper(box)
        box.show()
        box.resize(320, 32)
        _app.processEvents()
        # 原生样式有时会自行撑开实际宽度，最小宽度才能证明过滤器确实收到了事件。
        self.assertGreater(box.lineEdit().minimumWidth(), 0.8 * box.width())

    def test_survives_stylesheet_reapply(self) -> None:
        """换主题（重新套样式）之后不能又塌回去。"""
        box = self._box()
        _app.setStyleSheet(theme.STYLESHEET)
        _app.processEvents()
        self.assertGreater(box.lineEdit().width(), 0.8 * box.width())

    def test_arrow_style_is_fine(self) -> None:
        """带箭头的数字框不受这个坑影响。"""
        box = QDoubleSpinBox()
        box.setRange(-1e12, 1e12)
        box.setValue(1.0)
        box.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.UpDownArrows)
        box.resize(318, 32)
        box.show()
        self.addCleanup(box.deleteLater)
        _app.processEvents()
        self.assertGreater(box.lineEdit().width(), 0.5 * box.width())


class SourceGuardTest(unittest.TestCase):
    """防止以后又有人直接写 setButtonSymbols(NoButtons) 把数字弄没。"""

    def test_no_direct_no_buttons_outside_helper(self) -> None:
        root = pathlib.Path(__file__).resolve().parent.parent / "icomm"
        offenders = []
        for path in root.rglob("*.py"):
            if path.name == "spin.py":
                continue
            text = path.read_text(encoding="utf-8")
            if "ButtonSymbols.NoButtons" in text:
                offenders.append(str(path.relative_to(root)))
        self.assertEqual(
            offenders,
            [],
            "这些文件直接用了 ButtonSymbols.NoButtons（数字会看不见），"
            "请改用 icomm.ui.spin.no_arrows",
        )

    def test_helper_is_used_by_no_arrow_widgets(self) -> None:
        """确认该用助手的地方真的用了（避免改了又被回退）。"""
        root = pathlib.Path(__file__).resolve().parent.parent / "icomm"
        users = [
            path
            for path in root.rglob("*.py")
            if "from ..spin import no_arrows" in path.read_text(encoding="utf-8")
        ]
        self.assertGreaterEqual(len(users), 10)


if __name__ == "__main__":
    unittest.main()
