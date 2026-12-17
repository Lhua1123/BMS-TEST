"""全局表格基础规范：表头/行高与表头最小列宽统一在这里计算。"""

from typing import Iterable, Optional

from PyQt5.QtCore import QEvent, QObject, Qt, QTimer
from PyQt5.QtGui import QFontMetrics
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QTableView,
)


TABLE_FONT_FAMILY = "Microsoft YaHei"
TABLE_FONT_POINT_SIZE = 10
TABLE_HEADER_MIN_HEIGHT = 36
TABLE_ROW_MIN_HEIGHT = 34
TABLE_HEADER_WIDTH_GUTTER = 4


def fit_header_widths(
    table: QTableView,
    columns: Optional[Iterable[int]] = None,
) -> None:
    """在不缩窄用户列宽的前提下，保证每个表头文字完整显示。"""
    header = table.horizontalHeader()
    model = header.model()
    if model is None:
        return

    font_metrics = QFontMetrics(header.font())
    selected = list(range(table.columnCount())) if columns is None else list(columns)
    for column in selected:
        if column < 0 or column >= table.columnCount():
            continue
        text = model.headerData(column, Qt.Horizontal, Qt.DisplayRole)
        if text in (None, ""):
            continue

        text_width = (
            font_metrics.horizontalAdvance(str(text))
            if hasattr(font_metrics, "horizontalAdvance")
            else font_metrics.width(str(text))
        )
        try:
            style_width = header.sectionSizeFromContents(column).width()
        except Exception:
            style_width = text_width + 28
        needed = max(text_width + 28, style_width) + TABLE_HEADER_WIDTH_GUTTER

        resize_mode = header.sectionResizeMode(column)
        if resize_mode == QHeaderView.Stretch:
            if table.columnWidth(column) < needed:
                header.setSectionResizeMode(column, QHeaderView.Interactive)
                table.setColumnWidth(column, needed)
        elif resize_mode != QHeaderView.ResizeToContents:
            table.setColumnWidth(column, max(table.columnWidth(column), needed))


def apply_table_baseline(
    table: QTableView,
    *,
    fit_headers: bool = True,
) -> None:
    """统一表头高度、行高和表头宽度，不改动各表已有的字号/选择模式。"""
    header = table.horizontalHeader()
    header_metrics = QFontMetrics(header.font())
    header_height = max(
        TABLE_HEADER_MIN_HEIGHT,
        header.sizeHint().height(),
        header_metrics.height() + 18,
        header.minimumHeight(),
    )
    header.setFixedHeight(header_height)

    vertical_header = table.verticalHeader()
    row_height = max(TABLE_ROW_MIN_HEIGHT, vertical_header.defaultSectionSize())
    vertical_header.setMinimumSectionSize(TABLE_ROW_MIN_HEIGHT)
    vertical_header.setDefaultSectionSize(row_height)
    for row in range(table.rowCount()):
        if table.rowHeight(row) < TABLE_ROW_MIN_HEIGHT:
            table.setRowHeight(row, TABLE_ROW_MIN_HEIGHT)

    if fit_headers:
        fit_header_widths(table)


def set_row_selection(table: QTableView, *, extended: bool = False) -> None:
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setSelectionMode(
        QAbstractItemView.ExtendedSelection
        if extended
        else QAbstractItemView.SingleSelection
    )


class _TableStandardEventFilter(QObject):
    """页面表格显示时自动套用基础规范，覆盖新建的各类 QTableWidget。"""

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Show, QEvent.Resize) and isinstance(watched, QTableView):
            if watched.property("_bmsTableBaselinePending"):
                return False
            watched.setProperty("_bmsTableBaselinePending", True)

            def apply_when_laid_out(table=watched):
                try:
                    apply_table_baseline(table)
                    table.setProperty("_bmsTableBaselinePending", False)
                except Exception:
                    try:
                        table.setProperty("_bmsTableBaselinePending", False)
                    except Exception:
                        pass

            QTimer.singleShot(0, apply_when_laid_out)
        return False


def install_table_standard_filter(app) -> None:
    """为同一 QApplication 安装一次全局表格显示过滤器。"""
    if app is None or app.property("_bmsTableStandardFilterInstalled"):
        return
    table_filter = _TableStandardEventFilter(app)
    table_filter.setObjectName("bmsTableStandardFilter")
    app.installEventFilter(table_filter)
    app.setProperty("_bmsTableStandardFilterInstalled", True)
