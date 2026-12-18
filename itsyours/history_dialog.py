"""780x520 History Dialog with 6-clock timing bars matching HistoryView.swift."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPainter
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .popover import StepGlyphWidget
from .settings_store import StepRecord, TaskRecord
from .theme import current_palette

CLOCK_NAMES = ("See", "Send", "Think", "Act", "App", "Check")


class ClockBarWidget(QWidget):
    """Horizontal stacked 6-clock bar for one action step."""

    def __init__(self, step: StepRecord, scale_ms: float, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.step = step
        self.scale_ms = max(1.0, scale_ms)
        self.setFixedSize(230, 14)
        vals = [step.see or 0.0, step.send or 0.0, step.think or 0.0, step.act or 0.0, step.app or 0.0, step.check or 0.0]
        self.setToolTip("  ".join(f"{name} {int(v)} ms" for name, v in zip(CLOCK_NAMES, vals)))

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pal = current_palette()
        c_send = QColor(pal.ink3)
        c_send.setAlphaF(0.5)
        c_act = QColor(pal.canopy_hi)
        c_act.setAlphaF(0.65)
        c_check = QColor(pal.sky)
        c_check.setAlphaF(0.45)
        colors = (pal.ink3, c_send, pal.canopy, c_act, pal.sky, c_check)

        vals = [self.step.see or 0.0, self.step.send or 0.0, self.step.think or 0.0, self.step.act or 0.0, self.step.app or 0.0, self.step.check or 0.0]
        x = 0.0
        total_w = float(self.width())
        for col, val in zip(colors, vals):
            if val <= 0:
                continue
            w = max(2.0, val / self.scale_ms * total_w)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(col)
            p.drawRoundedRect(int(round(x)), 2, int(round(min(w, total_w - x))), 10, 2.0, 2.0)
            x += w + 1.0
            if x >= total_w:
                break
        p.end()


class HistoryDialog(QDialog):
    """Task history viewer with search, 6-clock timing breakdown, and Dry-run replay."""

    replay_requested = Signal(str)

    def __init__(self, tasks: list[TaskRecord], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("ItsYours History")
        self.resize(780, 520)
        self._tasks = list(tasks)
        self._filtered: list[TaskRecord] = list(tasks)
        self._selected: TaskRecord | None = None
        self._build_ui()
        self._apply_theme()
        self.set_tasks(tasks)

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        left = QFrame()
        left.setObjectName("HistorySidebar")
        left.setFixedWidth(240)
        l_lay = QVBoxLayout(left)
        l_lay.setContentsMargins(10, 10, 10, 10)
        l_lay.setSpacing(8)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search tasks")
        self.search_edit.textChanged.connect(self._apply_filter)
        l_lay.addWidget(self.search_edit)

        self.task_list = QListWidget()
        self.task_list.currentRowChanged.connect(self._on_selected_row)
        l_lay.addWidget(self.task_list, 1)
        root.addWidget(left)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.detail_host = QWidget()
        self.detail_lay = QVBoxLayout(self.detail_host)
        self.detail_lay.setContentsMargins(20, 18, 20, 18)
        self.detail_lay.setSpacing(12)
        scroll.setWidget(self.detail_host)
        root.addWidget(scroll, 1)

    def set_tasks(self, tasks: list[TaskRecord]) -> None:
        self._tasks = list(tasks)
        self._apply_filter()

    def _apply_filter(self) -> None:
        q = self.search_edit.text().strip().lower()
        self._filtered = [t for t in self._tasks if not q or q in t.title.lower()]
        self.task_list.blockSignals(True)
        self.task_list.clear()
        for t in self._filtered:
            ts = datetime.fromtimestamp(t.started).strftime("%b %d %H:%M")
            status = "✓" if t.landed else ("…" if t.state == "active" else "✕")
            item = QListWidgetItem(f"{status}  {t.title[:36]}\n     {ts} · {t.duration:.1f} s")
            self.task_list.addItem(item)
        self.task_list.blockSignals(False)
        if self._filtered:
            self.task_list.setCurrentRow(0)
            self._render_detail(self._filtered[0])
        else:
            self._render_detail(None)

    def _on_selected_row(self, row: int) -> None:
        if 0 <= row < len(self._filtered):
            self._render_detail(self._filtered[row])

    def _render_detail(self, task: TaskRecord | None) -> None:
        self._selected = task
        while self.detail_lay.count():
            child = self.detail_lay.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
            elif child.layout():
                self._clear_layout(child.layout())

        if task is None:
            empty = QLabel("No tasks yet" if not self.search_edit.text().strip() else "No tasks match your search")
            empty.setObjectName("Muted")
            self.detail_lay.addWidget(empty)
            self.detail_lay.addStretch(1)
            return

        title = QLabel(task.title)
        title.setWordWrap(True)
        title.setObjectName("DetailTitle")
        self.detail_lay.addWidget(title)

        ts = datetime.fromtimestamp(task.started).strftime("%b %d %H:%M")
        meta = QLabel(f"{ts} · {task.mode.capitalize()} · {len(task.steps)} actions · {task.duration:.1f} s")
        meta.setObjectName("Muted")
        self.detail_lay.addWidget(meta)

        if task.notes:
            notes_box = QFrame()
            notes_box.setObjectName("SunkenCard")
            n_lay = QVBoxLayout(notes_box)
            n_lay.setContentsMargins(12, 10, 12, 10)
            n_lbl = QLabel(" ".join(task.notes))
            n_lbl.setWordWrap(True)
            n_lay.addWidget(n_lbl)
            self.detail_lay.addWidget(notes_box)

        # Legend
        pal = current_palette()
        c_send = QColor(pal.ink3)
        c_send.setAlphaF(0.5)
        c_act = QColor(pal.canopy_hi)
        c_act.setAlphaF(0.65)
        c_check = QColor(pal.sky)
        c_check.setAlphaF(0.45)
        legend_row = QHBoxLayout()
        legend_row.setSpacing(10)
        for name, col in zip(CLOCK_NAMES, (pal.ink3, c_send, pal.canopy, c_act, pal.sky, c_check)):
            swatch = QFrame()
            swatch.setFixedSize(8, 8)
            swatch.setStyleSheet(f"background: rgba({col.red()},{col.green()},{col.blue()},{col.alpha()}); border-radius: 2px;")
            legend_row.addWidget(swatch)
            lbl = QLabel(name)
            lbl.setObjectName("Muted")
            legend_row.addWidget(lbl)
        legend_row.addStretch(1)
        self.detail_lay.addLayout(legend_row)

        scale_ms = max([s.total_ms for s in task.steps] + [1.0])
        for idx, step in enumerate(task.steps, start=1):
            row = QHBoxLayout()
            row.setSpacing(8)
            num_lbl = QLabel(str(idx))
            num_lbl.setObjectName("Mono")
            num_lbl.setFixedWidth(18)
            row.addWidget(num_lbl)

            text_col = QVBoxLayout()
            text_col.setSpacing(1)
            line_lbl = QLabel(step.line)
            line_lbl.setObjectName("Mono")
            text_col.addWidget(line_lbl)
            sub_lbl = QLabel(step.text)
            sub_lbl.setObjectName("Muted")
            text_col.addWidget(sub_lbl)
            row.addLayout(text_col, 1)

            row.addWidget(StepGlyphWidget("done" if step.ok else "failed"))
            row.addWidget(ClockBarWidget(step, scale_ms))

            tot_lbl = QLabel(f"{step.total_ms / 1000.0:.2f} s")
            tot_lbl.setObjectName("Mono")
            tot_lbl.setFixedWidth(54)
            tot_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            row.addWidget(tot_lbl)

            holder = QWidget()
            holder.setLayout(row)
            row.setContentsMargins(0, 4, 0, 4)
            self.detail_lay.addWidget(holder)

        actions = QHBoxLayout()
        replay_btn = QPushButton("Replay in Dry-run")
        replay_btn.setObjectName("SecondaryBtn")
        replay_btn.clicked.connect(lambda: self.replay_requested.emit(task.title))
        actions.addWidget(replay_btn)

        copy_btn = QPushButton("Copy log")
        copy_btn.setObjectName("SecondaryBtn")
        copy_btn.clicked.connect(lambda: self._copy_log(task))
        actions.addWidget(copy_btn)
        actions.addStretch(1)
        self.detail_lay.addLayout(actions)
        self.detail_lay.addStretch(1)

    @staticmethod
    def _clear_layout(lay: Any) -> None:
        while lay.count():
            item = lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
            elif item.layout():
                HistoryDialog._clear_layout(item.layout())

    def _copy_log(self, task: TaskRecord) -> None:
        text = "\n".join(f"{s.line}\t{s.total_ms / 1000.0:.2f} s" for s in task.steps)
        cb = QGuiApplication.clipboard()
        if cb:
            cb.setText(text)

    def _apply_theme(self) -> None:
        pal = current_palette()
        self.setStyleSheet(
            f"""
            QDialog {{ background: {pal.surface.name()}; color: {pal.ink.name()}; }}
            QFrame#HistorySidebar {{
                background: {pal.surface_sunken.name()};
                border-right: 1px solid rgba({pal.ink.red()},{pal.ink.green()},{pal.ink.blue()},25);
            }}
            QListWidget {{ background: transparent; border: none; color: {pal.ink.name()}; }}
            QListWidget::item {{ padding: 6px; border-radius: 6px; }}
            QListWidget::item:selected {{ background: {pal.canopy_soft.name()}; }}
            QLineEdit {{
                background: {pal.surface.name()};
                color: {pal.ink.name()};
                border: 1px solid rgba({pal.ink.red()},{pal.ink.green()},{pal.ink.blue()},38);
                border-radius: 6px;
                padding: 4px 8px;
            }}
            QFrame#SunkenCard {{ background: {pal.surface_sunken.name()}; border-radius: 10px; }}
            QLabel {{ color: {pal.ink.name()}; }}
            QLabel#DetailTitle {{ font-size: 16px; font-weight: 600; }}
            QLabel#Muted {{ color: {pal.ink2.name()}; font-size: 11.5px; }}
            QLabel#Mono {{ font-family: Consolas; font-size: 11px; color: {pal.ink.name()}; }}
            QPushButton#SecondaryBtn {{
                background: {pal.surface_sunken.name()};
                color: {pal.ink.name()};
                border: 1px solid rgba({pal.ink.red()},{pal.ink.green()},{pal.ink.blue()},40);
                border-radius: 7px;
                padding: 5px 12px;
            }}
            """
        )
