"""
Main window for NativMix.

Native Qt controls with palette-driven faders and system theme updates.
The responsive toolbar combines profile actions and view settings. Channel
strips keep mute, volume and assignment visible, with advanced edits in menus.
Settings sit left of the mixer, moving below it in narrow windows. Channel actions
live in the toolbar. Faders grow with the window and show a denser scale.
"""

from __future__ import annotations

import logging
import math
import os
import time
from typing import TYPE_CHECKING, cast

from PyQt6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSettings,
    QSignalBlocker,
    QSize,
    Qt,
    QTimer,
    QUrl,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import (
    QAction,
    QColor,
    QCursor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QIcon,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPalette,
    QPen,
    QPixmap,
    QScreen,
)
from PyQt6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDial,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGraphicsDropShadowEffect,
    QGraphicsOpacityEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizeGrip,
    QSizePolicy,
    QSlider,
    QSplitter,
    QStyle,
    QStyleOption,
    QStyleOptionFocusRect,
    QStyleOptionSlider,
    QStyleOptionToolButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from nativmix.gui.crossfader_bar import CrossfaderBar
from nativmix.gui.crossfader_layout import channel_eligible_for_side
from nativmix.gui.media_binding import MediaBindingButton
from nativmix.gui.mixer_facade import LocalMixerFacade, RemoteMixerFacade
from nativmix.gui.settings_panel import SettingsPanel, _ElidedLabel, _palette_contrast_ratio, _ResponsiveFlow
from nativmix.utils.config_manager import ConfigManager
from nativmix.utils.midi_ports import midi_device_key, normalize_midi_device_name
from nativmix.utils.paths import get_desktop_file_name, is_windows
from nativmix.utils.qt_utils import _slot_guard
from nativmix.utils.update_checker import RELEASE_PAGE_URL, UpdateChecker

if TYPE_CHECKING:
    from nativmix.audio.base import AudioBackendBase
    from nativmix.audio.manager import PipeWireManager
    from nativmix.hardware.arduino import ArduinoThread
    from nativmix.hardware.midi import MidiThread
    from nativmix.utils.profile_manager import ProfileManager

logger = logging.getLogger(__name__)
MixerFacade = LocalMixerFacade | RemoteMixerFacade


def _menu_action(menu: QMenu, text: str) -> QAction:
    action = QAction(text, menu)
    menu.addAction(action)
    return action


def _confirm_destructive(parent: QWidget, title: str, text: str) -> bool:
    """Ask before an action that discards channel assignments; Cancel is the default."""
    reply = QMessageBox.warning(
        parent,
        title,
        text,
        QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
        QMessageBox.StandardButton.Cancel,
    )
    return reply == QMessageBox.StandardButton.Ok


class _TargetPicker(QWidget):
    """Staged app/device selection; dismissing the menu leaves mappings untouched."""

    applied = pyqtSignal(str, object)

    def __init__(
        self,
        targets: list[tuple[str, str, str, bool]],
        mode: str,
        selected: set[str],
        allow_manual: bool,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._mode = mode
        self._choices: list[tuple[QCheckBox, str, str, bool]] = []
        self.setMinimumWidth(300)
        layout = QVBoxLayout(self)
        body = QWidget()
        rows = QVBoxLayout(body)
        rows.setContentsMargins(4, 4, 4, 4)
        for category, heading in (("app", "Apps"), ("hardware", "Audio devices")):
            rows.addWidget(QLabel(heading))
            matching = [target for target in targets if target[2] == category]
            if not matching:
                rows.addWidget(QLabel("No active apps" if category == "app" else "No audio devices"))
            for key, label, target_mode, available in matching:
                checkbox = QCheckBox(label if available else f"{label} (unavailable)")
                checkbox.setChecked(target_mode == mode and key in selected)
                checkbox.setToolTip(label if available else f"{label}\nSaved target; waiting for it to reconnect.")
                special = target_mode == "hardware" or label.lower() in {"system master", "other apps"}
                self._choices.append((checkbox, key, target_mode, special))
                checkbox.toggled.connect(
                    lambda checked, control=checkbox: self._on_choice_toggled(control, checked)
                )
                rows.addWidget(checkbox)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(body)
        scroll.setMinimumHeight(100)
        scroll.setMaximumHeight(260)
        layout.addWidget(scroll)
        hint = QLabel(
            "Select multiple apps or one audio device.\nA device or special target replaces the other selections."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self._manual_name = QLineEdit()
        self._manual_name.setPlaceholderText("Pin an app by name")
        self._manual_name.setAccessibleName("App name to pin")
        self._manual_name.setVisible(allow_manual)
        self._manual_name.textChanged.connect(self._on_manual_name_changed)
        self._manual_name.returnPressed.connect(self._apply)
        layout.addWidget(self._manual_name)
        apply = QPushButton("Apply selection")
        apply.clicked.connect(self._apply)
        layout.addWidget(apply)

    def _on_choice_toggled(self, control: QCheckBox, checked: bool) -> None:
        if not checked:
            return
        chosen = next(choice for choice in self._choices if choice[0] is control)
        self._mode = chosen[2]
        for checkbox, _key, mode, special in self._choices:
            if checkbox is not control and (chosen[3] or special or mode != chosen[2]):
                checkbox.setChecked(False)
        if chosen[3]:
            self._manual_name.clear()

    def _on_manual_name_changed(self, text: str) -> None:
        if text.strip():
            self._mode = "app"
            for checkbox, _key, _mode, special in self._choices:
                if special or text.strip().lower() in {"system master", "other apps"}:
                    checkbox.setChecked(False)

    def _apply(self, checked: bool = False) -> None:
        keys = [key for checkbox, key, _mode, _special in self._choices if checkbox.isChecked()]
        name = self._manual_name.text().strip()
        if name and name not in keys:
            keys.append(name)
        self.applied.emit(self._mode, keys)


def _format_midi_binding(midi_channel: int, cc: int | None, empty: str) -> str:
    """Format a compact protocol-channel/CC label."""
    return f"{midi_channel + 1}:{cc}" if cc is not None else f"{midi_channel + 1}:{empty}"


def _describe_midi_binding(kind: str, midi_channel: int, cc: int | None) -> str:
    """Return the full accessible description for a compact MIDI binding."""
    binding = (
        f"MIDI channel {midi_channel + 1}, CC {cc}"
        if cc is not None
        else f"MIDI channel {midi_channel + 1}, unassigned"
    )
    return f"{kind} MIDI binding: {binding}"

def _midi_edit_icon(theme_name: str, glyph: int = 12, slot: int = 16) -> QIcon:
    """
    Draw a theme icon into a fixed transparent slot so MIDI binding
    icons share the same left edge.
    """
    src = QIcon.fromTheme(theme_name).pixmap(glyph, glyph)
    if src.isNull():
        return QIcon.fromTheme(theme_name)
    canvas = QPixmap(slot, slot)
    canvas.fill(Qt.GlobalColor.transparent)
    painter = QPainter(canvas)
    # Bias slightly toward the text so the glyph clears the left border.
    x = max(0, (slot - glyph) // 2 + 1)
    y = max(0, (slot - glyph) // 2)
    painter.drawPixmap(x, y, src)
    painter.end()
    return QIcon(canvas)


def _style_midi_edit_button(btn: QToolButton) -> None:
    """Smaller type + icon so the MIDI binding buttons fit and match each other."""
    font = btn.font()
    if font.pointSize() > 0:
        font.setPointSize(max(8, font.pointSize() - 2))
    else:
        font.setPointSize(8)
    btn.setFont(font)
    btn.setIconSize(QSize(16, 16))
    btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
    btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    # Keep the previous control height — padding must not shrink the strip buttons.
    btn.setMinimumHeight(28)
    btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
    # Horizontal padding only for icon clearance; vertical padding keeps height stable.
    btn.setStyleSheet("QToolButton { padding-left: 6px; padding-right: 2px; padding-top: 4px; padding-bottom: 4px; }")


def _is_gnome_x11() -> bool:
    """True if running on GNOME under X11 (xcb platform)."""
    if QGuiApplication.platformName() != "xcb":
        return False
    return "GNOME" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper()


def _is_kde_x11() -> bool:
    """True if running on KDE Plasma under X11 (xcb platform)."""
    if QGuiApplication.platformName() != "xcb":
        return False
    return "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper()



# ---------------------------------------------------------------------------
# Editable channel label (double-click to rename)
# ---------------------------------------------------------------------------


def _label_foreground(background: str | None) -> QColor:
    """Return the text color for a channel name label on *background*."""
    if not background:
        return QApplication.palette().color(QPalette.ColorRole.Highlight)
    surface = QColor(background)
    return max(
        (QColor("black"), QColor("white")),
        key=lambda color: _palette_contrast_ratio(color, surface),
    )


class _ChannelLabelDialog(QDialog):
    """Edit a channel's name and name-label color together."""

    def __init__(
        self,
        name: str,
        color: str | None,
        colors_supported: bool,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Edit Channel Label")
        self._color = color

        self._name_edit = QLineEdit(name)
        self._name_edit.selectAll()
        self._preview = _EditableChannelLabel("")
        self._preview.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self._preview.setMinimumWidth(120)
        self._choose_btn = QPushButton("Choose…")
        self._choose_btn.clicked.connect(self._choose_color)
        self._theme_btn = QPushButton("Use theme")
        self._theme_btn.clicked.connect(self._use_theme_color)
        for button in (self._choose_btn, self._theme_btn):
            button.setAutoDefault(False)
            button.setEnabled(colors_supported)
        if not colors_supported:
            self._choose_btn.setToolTip("The connected receiver does not support channel colors.")

        color_row = QHBoxLayout()
        color_row.addWidget(self._choose_btn)
        color_row.addWidget(self._theme_btn)
        color_row.addStretch(1)

        form = QFormLayout()
        form.addRow("Name:", self._name_edit)
        form.addRow("Label color:", color_row)
        form.addRow("Preview:", self._preview)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self._buttons)

        self._name_edit.textChanged.connect(self._update_preview)
        self._update_preview()

    def name(self) -> str:
        return self._name_edit.text().strip()

    def color(self) -> str | None:
        return self._color

    @_slot_guard
    def _choose_color(self, checked: bool = False) -> None:
        initial = QColor(self._color or QApplication.palette().color(QPalette.ColorRole.Window).name())
        color = QColorDialog.getColor(initial, self, "Channel name label color")
        if color.isValid():
            self._color = color.name()
            self._update_preview()

    @_slot_guard
    def _use_theme_color(self, checked: bool = False) -> None:
        self._color = None
        self._update_preview()

    def _update_preview(self, _text: str = "") -> None:
        self._preview.setText(self._name_edit.text().strip() or " ")
        self._preview.setToolTip("")
        self._preview.set_colors(self._color, _label_foreground(self._color))
        self._theme_btn.setEnabled(self._choose_btn.isEnabled() and self._color is not None)
        ok = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok is not None:
            ok.setEnabled(bool(self.name()))


class _EditableChannelLabel(_ElidedLabel):
    """QLabel that requests the name/color editor on double-click.

    Single Ctrl-Click or Shift-Click emits ``select_requested`` (with the
    raw modifiers int) so the parent ChannelWidget can forward the event to
    MainWindow for multi-strip selection handling.
    """

    edit_requested = pyqtSignal()
    #: Emitted when the label is clicked with Ctrl or Shift held.
    #: Carries the raw modifiers value (int cast of Qt.KeyboardModifiers).
    select_requested = pyqtSignal(int)

    def __init__(self, text: str = "", parent=None) -> None:
        self._background_color: QColor | None = None
        self._foreground_color: QColor | None = None
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))

    def set_colors(self, background: str | None, foreground: QColor) -> None:
        self._background_color = QColor(background) if background else None
        self._foreground_color = QColor(foreground)
        self._apply_foreground()
        self.update()

    def _apply_foreground(self) -> None:
        if self._foreground_color is None:
            return
        palette = self.palette()
        role = QPalette.ColorRole.WindowText
        groups = (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive, QPalette.ColorGroup.Disabled)
        if all(palette.color(group, role) == self._foreground_color for group in groups):
            return
        palette.setColor(role, self._foreground_color)
        self.setPalette(palette)

    def changeEvent(self, event: QEvent | None) -> None:
        super().changeEvent(event)
        # Stylesheet repolishes and theme changes can reset the palette; keep the contrast text color.
        if event is not None and event.type() in (QEvent.Type.PaletteChange, QEvent.Type.StyleChange):
            self._apply_foreground()

    def paintEvent(self, event: QPaintEvent | None) -> None:
        if self._background_color is not None:
            painter = QPainter(self)
            painter.fillRect(self.rect(), self._background_color)
            painter.end()
        super().paintEvent(event)

    def mousePressEvent(self, event) -> None:
        mods = event.modifiers()
        ctrl = Qt.KeyboardModifier.ControlModifier
        shift = Qt.KeyboardModifier.ShiftModifier
        if mods & (ctrl | shift):
            self.select_requested.emit(mods.value)
            event.accept()
            return
        super().mousePressEvent(event)

    def setText(self, text: str | None) -> None:
        super().setText(text)
        self.setToolTip(f"{self.fullText()}\nDouble-click to edit name and color")

    def mouseDoubleClickEvent(self, event) -> None:
        if event is not None and event.button() == Qt.MouseButton.LeftButton:
            self.edit_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class _ChannelReorderGrip(QWidget):
    """Native drag handle for mouse reordering, plus keyboard and menu reordering."""

    drag_started = pyqtSignal(int, object)
    drag_moved = pyqtSignal(int, object)
    drag_finished = pyqtSignal(int, object)
    move_requested = pyqtSignal(int, int)

    def __init__(self, channel_index: int, parent=None) -> None:
        super().__init__(parent)
        self._channel_index = channel_index
        self._press_global: QPoint | None = None
        self._dragging = False
        style = self.style()
        extent = style.pixelMetric(QStyle.PixelMetric.PM_ToolBarHandleExtent) if style is not None else 0
        self.setFixedHeight(max(10, extent))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setCursor(QCursor(Qt.CursorShape.OpenHandCursor))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(f"Reorder channel {channel_index + 1}")
        self.setToolTip(
            "Drag this handle to reorder the channel. "
            "Right-click or use Left/Right while focused for keyboard reordering."
        )
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)

    def paintEvent(self, event: QPaintEvent | None) -> None:
        style = self.style()
        if style is None:
            return
        painter = QPainter(self)
        option = QStyleOption()
        option.initFrom(self)
        # Without State_Horizontal the style draws the handle of a vertical
        # toolbar: a horizontal row of grip dots/lines.
        option.state &= ~QStyle.StateFlag.State_Horizontal
        handle_width = min(self.width(), self.fontMetrics().horizontalAdvance("MMM"))
        option.rect = QRect((self.width() - handle_width) // 2, 0, handle_width, self.height())
        style.drawPrimitive(QStyle.PrimitiveElement.PE_IndicatorToolBarHandle, option, painter, self)
        if self.hasFocus():
            focus = QStyleOptionFocusRect()
            focus.initFrom(self)
            style.drawPrimitive(QStyle.PrimitiveElement.PE_FrameFocusRect, focus, painter, self)
        painter.end()

    def changeEvent(self, event: QEvent | None) -> None:
        if event is not None and event.type() == QEvent.Type.EnabledChange:
            shape = Qt.CursorShape.OpenHandCursor if self.isEnabled() else Qt.CursorShape.ArrowCursor
            self.setCursor(QCursor(shape))
        super().changeEvent(event)

    def _show_context_menu(self, pos: QPoint) -> None:
        menu = QMenu(self)
        move_left = QAction("Move channel left", self)
        move_left.triggered.connect(lambda _checked=False: self.move_requested.emit(self._channel_index, -1))
        menu.addAction(move_left)
        move_right = QAction("Move channel right", self)
        move_right.triggered.connect(lambda _checked=False: self.move_requested.emit(self._channel_index, 1))
        menu.addAction(move_right)
        menu.exec(self.mapToGlobal(pos))

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Left:
            self.move_requested.emit(self._channel_index, -1)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Right:
            self.move_requested.emit(self._channel_index, 1)
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global = event.globalPosition().toPoint()
            self._dragging = False
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._press_global is not None and event.buttons() & Qt.MouseButton.LeftButton:
            global_pos = event.globalPosition().toPoint()
            drag_distance = (global_pos - self._press_global).manhattanLength()
            if not self._dragging and drag_distance >= QApplication.startDragDistance():
                self._dragging = True
                self.setCursor(QCursor(Qt.CursorShape.ClosedHandCursor))
                self.grabMouse()
                self.drag_started.emit(self._channel_index, self._press_global)
            if self._dragging:
                self.drag_moved.emit(self._channel_index, global_pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._press_global is not None:
            if QWidget.mouseGrabber() is self:
                self.releaseMouse()
            if self._dragging:
                self.drag_finished.emit(self._channel_index, event.globalPosition().toPoint())
            self._press_global = None
            self._dragging = False
            self.setCursor(QCursor(Qt.CursorShape.OpenHandCursor))
            event.accept()
            return
        super().mouseReleaseEvent(event)


# ---------------------------------------------------------------------------
# Single mapped-app row (remove button + name)
# ---------------------------------------------------------------------------


class _AppRow(QWidget):
    """[×] [name]  – one per assigned app inside a channel."""

    routing_pause_toggled = pyqtSignal(str, bool)

    def __init__(self, app_name: str, on_remove, parent=None) -> None:
        super().__init__(parent)
        self.app_name = app_name
        self._routing_paused = False
        self._unresolved = False
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)

        self._remove_btn = QToolButton()
        self._remove_btn.setIcon(QIcon.fromTheme("list-remove"))
        self._remove_btn.setFixedSize(QSize(18, 18))
        self._remove_btn.setAutoRaise(True)
        self._remove_btn.setToolTip("Remove app.")
        self._remove_btn.clicked.connect(on_remove)

        self._name_label = QLabel()
        self._name_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._name_label.setToolTip(f"App: {app_name}")
        if app_name in ("System Master", "Other Apps"):
            font = self._name_label.font()
            font.setBold(True)
            self._name_label.setFont(font)

        self._name_label.setText(app_name)

        layout.addWidget(self._remove_btn)
        layout.addWidget(self._name_label)

        if app_name.lower() not in {"system master", "other apps"}:
            self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self.customContextMenuRequested.connect(self._show_context_menu)
        self.update_dynamic_styles()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_elided_name()

    def _update_elided_name(self) -> None:
        available_width = self._name_label.contentsRect().width()
        if available_width <= 0:
            return
        self._name_label.setText(
            self._name_label.fontMetrics().elidedText(
                self.app_name,
                Qt.TextElideMode.ElideRight,
                available_width,
            )
        )

    def set_name_tooltip(self, text: str) -> None:
        """Set the tooltip on the app name label."""
        self._name_label.setToolTip(text)

    def set_unresolved(self, unresolved: bool) -> None:
        """
        Update the visual state to indicate whether the target app is currently
        visible in the audio graph.  When *unresolved* is True, the label is
        rendered in italic and the tooltip is updated with a sandbox hint.
        The binding is never removed — this is a display-only indicator.
        """
        self._unresolved = unresolved
        font = self._name_label.font()
        font.setItalic(unresolved)
        self._name_label.setFont(font)
        self._update_tooltip()

    def set_receiver_availability(self, available: bool | None) -> None:
        """Render only receiver-authored availability; unknown metadata stays neutral."""
        self._unresolved = available is False
        font = self._name_label.font()
        font.setItalic(self._unresolved)
        self._name_label.setFont(font)
        if available is False:
            self._name_label.setToolTip(
                f"Receiver target '{self.app_name}' is currently unavailable. "
                "The mapping is preserved."
            )
        elif available is True:
            self._name_label.setToolTip(f"Receiver target: {self.app_name}")

    def set_routing_paused(self, paused: bool) -> None:
        """Show a theme-safe routing-only pause state."""
        self._routing_paused = paused
        self.update_dynamic_styles()
        self._update_tooltip()

    def _update_tooltip(self) -> None:
        if self._routing_paused:
            self._name_label.setToolTip(
                f"App: {self.app_name}\n"
                "NativMix automatic routing is paused; volume and mute still apply."
            )
        elif self._unresolved:
            self._name_label.setToolTip(
                f"⚠ '{self.app_name}' is not currently visible in the audio graph.\n"
                "The binding is preserved and will be applied when the app reappears.\n"
                "(In Flatpak: app streams in other sandboxes may not be visible.)"
            )
        else:
            self._name_label.setToolTip(f"App: {self.app_name}")

    def _show_context_menu(self, pos: QPoint) -> None:
        menu = QMenu(self)
        label = "Resume NativMix routing" if self._routing_paused else "Pause NativMix routing"
        action = QAction(label, self)
        action.setToolTip(
            "Only automatic stream moves are paused. The mapping, volume, and mute controls remain active."
        )
        action.triggered.connect(
            lambda _checked=False: self.routing_pause_toggled.emit(self.app_name, not self._routing_paused)
        )
        menu.addAction(action)
        menu.exec(self.mapToGlobal(pos))

    def update_dynamic_styles(self) -> None:
        """Tint the X button to match the system Highlight color and apply custom hover state."""
        palette = QApplication.palette()
        accent_color = palette.color(QPalette.ColorRole.Highlight)
        accent_hex = accent_color.name()

        base_icon = QIcon.fromTheme("list-remove").pixmap(18, 18)

        if not base_icon.isNull():
            tinted = QPixmap(base_icon.size())
            tinted.fill(Qt.GlobalColor.transparent)
            painter = QPainter(tinted)
            painter.drawPixmap(0, 0, base_icon)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
            painter.fillRect(tinted.rect(), accent_color)
            painter.end()
            self._remove_btn.setIcon(QIcon(tinted))

        btn_style = f"""
        QToolButton:hover {{
            background-color: {accent_hex};
            border-radius: 4px;
        }}
        """
        self._remove_btn.setStyleSheet(btn_style)

        pal = self._name_label.palette()
        label_color = (
            palette.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText)
            if self._routing_paused
            else accent_color
        )
        pal.setColor(QPalette.ColorRole.WindowText, label_color)
        self._name_label.setPalette(pal)


# ---------------------------------------------------------------------------
# Per-channel column
# ---------------------------------------------------------------------------


ROOT_MARGINS = (4, 4, 4, 4)
COMPACT_ROOT_MARGINS = (4, 4, 4, 2)
ROOT_SPACING = 4
# Below this window width the side column moves underneath the mixer.
SIDE_PANEL_NARROW_WIDTH = 480
FADER_MIN_HEIGHT = 70
FADER_DEFAULT_HEIGHT = 180
WINDOW_MIN_HEIGHT = 210
FADER_GROOVE_WIDTH = 6
FADER_HANDLE_WIDTH = 20
# The slider is exactly as wide as its handle so the handle meets the scale ticks.
FADER_WIDTH = FADER_HANDLE_WIDTH
# Opacity of minor scale ticks and the ticks inside the fader handle.
FADER_MINOR_TICK_ALPHA = 0.55


class _Fader(QSlider):
    """Vertical volume slider that grows with the available window height."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Orientation.Vertical, parent)
        self.setMinimumHeight(FADER_MIN_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.setFixedWidth(FADER_WIDTH)

    def sizeHint(self) -> QSize:
        return QSize(FADER_WIDTH, FADER_DEFAULT_HEIGHT)

    def handle_rect(self) -> QRect:
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        style = self.style()
        assert style is not None
        return style.subControlRect(
            QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle, self
        )

    def value_font(self) -> QFont:
        """Largest font for which "100" fits inside the handle with 1 px padding."""
        text_rect = self.handle_rect().adjusted(2, 2, -2, -2)
        font = QFont(self.font())
        for pixel_size in range(max(6, text_rect.height() + 4), 4, -1):
            font.setPixelSize(pixel_size)
            metrics = QFontMetrics(font)
            if metrics.horizontalAdvance("100") <= text_rect.width() and metrics.capHeight() <= text_rect.height():
                break
        return font

    def paintEvent(self, event: QPaintEvent | None) -> None:
        super().paintEvent(event)
        # The 1 px border plus 1 px padding leaves the label room on every side of the handle.
        text_rect = self.handle_rect().adjusted(2, 2, -2, -2)
        if text_rect.width() <= 0 or text_rect.height() <= 0:
            return
        painter = QPainter(self)
        font = self.value_font()
        painter.setFont(font)
        painter.setPen(self.palette().color(QPalette.ColorRole.ButtonText))
        metrics = QFontMetrics(font)
        label = str(self.value())
        advance = metrics.horizontalAdvance(label)
        x = text_rect.left() + (text_rect.width() - advance) / 2
        y = text_rect.top() + (text_rect.height() + metrics.capHeight()) / 2
        painter.drawText(QPointF(x, y), label)
        # Ticks run from the inside of the handle border to 1 px short of the label,
        # dimmed like the minor scale ticks.
        color = QColor(self.palette().color(QPalette.ColorRole.WindowText))
        color.setAlphaF(FADER_MINOR_TICK_ALPHA)
        inner = self.handle_rect().adjusted(1, 1, -1, -1)
        tick_y = inner.top() + (inner.height() - 1) // 2
        text_left = math.floor(x)
        text_right = math.ceil(x + advance)
        left_width = text_left - 1 - inner.left()
        right_start = text_right + 1
        right_width = inner.right() + 1 - right_start
        if left_width > 0:
            painter.fillRect(QRect(inner.left(), tick_y, left_width, 1), color)
        if right_width > 0:
            painter.fillRect(QRect(right_start, tick_y, right_width, 1), color)
        painter.end()

    def handle_center_y(self, value: int) -> float:
        """Return the handle centre for *value* in this slider's coordinates."""
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        option.sliderPosition = value
        option.sliderValue = value
        style = self.style()
        assert style is not None
        rect = style.subControlRect(
            QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle, self
        )
        return rect.center().y() + 0.5


class _FaderScale(QWidget):
    """Volume scale painted beside a fader; labels get denser as the fader grows."""

    def __init__(self, slider: _Fader, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._slider = slider
        font = self.font()
        font.setPointSizeF(max(7.0, font.pointSizeF() - 1.5))
        self.setFont(font)
        self.setFixedWidth(self.fontMetrics().horizontalAdvance("100") + 6)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAccessibleName("Volume scale")
        slider.installEventFilter(self)

    def eventFilter(self, watched: QObject | None, event: QEvent | None) -> bool:
        if watched is self._slider and event is not None and event.type() in (
            QEvent.Type.Resize, QEvent.Type.Move, QEvent.Type.StyleChange,
        ):
            self.update()
        return super().eventFilter(watched, event)

    def marks(self) -> tuple[int, int]:
        """Return ``(label_step, minor_step)`` for the current fader travel."""
        top = self._slider.handle_center_y(100)
        bottom = self._slider.handle_center_y(0)
        px_per_unit = max(0.0, bottom - top) / 100
        line = self.fontMetrics().height()
        if px_per_unit >= line * 1.2:
            return 1, 0
        if 5 * px_per_unit >= line * 1.6:
            return 5, 1 if px_per_unit >= 4 else 0
        step = next((value for value in (10, 20, 25, 50) if value * px_per_unit >= line * 2.2), 50)
        minor = 5 if step in (10, 25) and 5 * px_per_unit >= 7 else 0
        return step, minor

    def paintEvent(self, event: QPaintEvent | None) -> None:
        painter = QPainter(self)
        offset = self._slider.mapTo(self.window(), QPoint(0, 0)).y() - self.mapTo(self.window(), QPoint(0, 0)).y()
        step, minor = self.marks()
        text = self.palette().color(QPalette.ColorRole.WindowText)
        dim = QColor(text)
        dim.setAlphaF(FADER_MINOR_TICK_ALPHA)
        metrics = self.fontMetrics()
        right = self.width() - 1
        for value in range(0, 101, minor or step):
            y = round(offset + self._slider.handle_center_y(value))
            major = value % step == 0
            color = dim if not major or (step <= 5 and value % 10) else text
            painter.setPen(color)
            painter.drawLine(right - (3 if major else 2), y, right, y)
            if major:
                label = str(value)
                painter.drawText(
                    right - 4 - metrics.horizontalAdvance(label),
                    y + (metrics.ascent() - metrics.descent()) // 2,
                    label,
                )
        painter.end()


class _VolumeDial(QDial):
    """Keyboard-accessible rotary control with an explicit 270-degree sweep."""

    _START_ANGLE = 225
    _SWEEP_ANGLE = 270

    def paintEvent(self, event: QPaintEvent | None) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        side = min(self.width(), self.height())
        radius = max(1.0, side / 2 - 7)
        center = QPointF(self.width() / 2, self.height() / 2)
        bounds = QRectF(center.x() - radius, center.y() - radius, radius * 2, radius * 2)
        palette = self.palette()
        group = QPalette.ColorGroup.Active if self.isEnabled() else QPalette.ColorGroup.Disabled
        foreground = palette.color(group, QPalette.ColorRole.WindowText)
        painter.setPen(QPen(foreground, 1))
        for index in range(11):
            angle = math.radians(self._START_ANGLE - self._SWEEP_ANGLE * index / 10)
            painter.drawLine(
                QPointF(center.x() + math.cos(angle) * (radius + 3), center.y() - math.sin(angle) * (radius + 3)),
                QPointF(center.x() + math.cos(angle) * (radius + 6), center.y() - math.sin(angle) * (radius + 6)),
            )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(foreground)
        painter.drawEllipse(center, radius - 4, radius - 4)

        span = round(
            self._SWEEP_ANGLE
            * 16
            * (self.value() - self.minimum())
            / max(1, self.maximum() - self.minimum())
        )
        angle = math.radians(self._START_ANGLE - span / 16)
        notch_start = QPointF(
            center.x() + math.cos(angle) * radius,
            center.y() - math.sin(angle) * radius,
        )
        notch_inner_radius = max(1.0, radius - 14)
        notch_end = QPointF(
            center.x() + math.cos(angle) * notch_inner_radius,
            center.y() - math.sin(angle) * notch_inner_radius,
        )
        painter.setPen(QPen(palette.color(group, QPalette.ColorRole.Window), 7, Qt.PenStyle.SolidLine))
        painter.drawLine(notch_start, notch_end)

        track = QPen(palette.color(group, QPalette.ColorRole.Mid), 5)
        track.setCapStyle(Qt.PenCapStyle.FlatCap)
        painter.setPen(track)
        painter.drawArc(bounds, self._START_ANGLE * 16, -self._SWEEP_ANGLE * 16)
        active = QPen(palette.color(group, QPalette.ColorRole.Highlight), 5)
        active.setCapStyle(Qt.PenCapStyle.FlatCap)
        painter.setPen(active)
        painter.drawArc(bounds, self._START_ANGLE * 16, -span)

        painter.setPen(QPen(palette.color(group, QPalette.ColorRole.Highlight), 5, Qt.PenStyle.SolidLine))
        painter.drawLine(notch_start, notch_end)
        font = painter.font()
        font.setUnderline(False)
        painter.setFont(font)
        value_text = str(self.value())
        if self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(palette.color(group, QPalette.ColorRole.Window), 1, Qt.PenStyle.SolidLine))
            painter.drawEllipse(center, 12, 12)
        painter.setPen(palette.color(group, QPalette.ColorRole.Window))
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, value_text)
        painter.end()

    def _set_value_from_position(self, position: QPointF) -> None:
        center_x = self.width() / 2
        center_y = self.height() / 2
        angle = math.degrees(math.atan2(center_y - position.y(), position.x() - center_x)) % 360
        progress = (self._START_ANGLE - angle) % 360
        if progress > self._SWEEP_ANGLE:
            progress = 0 if progress > (360 + self._SWEEP_ANGLE) / 2 else self._SWEEP_ANGLE
        value = self.minimum() + round(
            (self.maximum() - self.minimum()) * progress / self._SWEEP_ANGLE
        )
        self.setValue(value)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            self.setSliderDown(True)
            self._set_value_from_position(event.position())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self.isSliderDown():
            self._set_value_from_position(event.position())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.isSliderDown():
            self._set_value_from_position(event.position())
            self.setSliderDown(False)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class ChannelWidget(QFrame):
    """
    One vertical mixer channel column.

    Contains mute, level, fader, label, reorder grip, assignment picker,
    V-Sink/inversion preferences and channel options. Edit mode exposes MIDI
    bindings and explicit multi-selection; compact mode retains faders only.
    """

    #: Emitted when the channel label is Ctrl- or Shift-clicked.
    #: Carries (channel_index, modifiers_int) so MainWindow can handle
    #: multi-strip selection without needing access to internal widgets.
    strip_clicked = pyqtSignal(int, int)
    mute_hotkey_learn_requested = pyqtSignal(int)
    mute_hotkey_changed = pyqtSignal()
    audio_target_warning = pyqtSignal(str, str)
    minimum_height_changed = pyqtSignal()
    _crossfader_control = False

    def __init__(
        self,
        channel_index: int,
        config: ConfigManager | MixerFacade,
        backend: PipeWireManager | MixerFacade,
        is_midi: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._ch     = channel_index
        self._config: MixerFacade = (
            LocalMixerFacade(config, None, backend, self)
            if isinstance(config, ConfigManager)
            else cast(MixerFacade, config)
        )
        self._hotkey_config: ConfigManager | None = (
            config if isinstance(config, ConfigManager)
            else config.config if isinstance(config, LocalMixerFacade)
            else None
        )
        self._backend = backend
        self.is_midi_channel = is_midi
        self._show_midi_bindings = is_midi or self._config.is_remote
        self._selected = False
        self._compact_mode = False
        self._show_mixer_colors = True
        self._setup_controls_visible = True
        self._edit_mode = False
        self._remote_editable = True
        self._other_app_names: list[str] | None = None
        self._muted: bool = False
        self._target_warning_active = False
        self._slider_style_colors: tuple[str, str, str, str] | None = None
        self._gain_control_supported: bool = True
        self._v_sink_supported: bool = True
        self._mute_hotkey_learning = False
        self._last_unmapped_warning_at: float | None = None
        self._pending_target_warning: tuple[str, str, str] | None = None
        self._target_warning_timer = QTimer(self)
        self._target_warning_timer.setSingleShot(True)
        self._target_warning_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._target_warning_timer.setInterval(1000)
        self._target_warning_timer.timeout.connect(self._confirm_target_warning)
        logger.debug("Creating ChannelWidget: index=%d, is_midi=%s", channel_index, is_midi)
        if hasattr(self._config, "pending_changed"):
            self._config.pending_changed.connect(self._on_pending_changed)

        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)

        # ── Mute Button ────────────────────────────────────────────────
        self._mute_btn = QToolButton()
        self._mute_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._mute_btn.setAutoRaise(True)
        self._mute_btn.setIconSize(QSize(16, 16))
        self._mute_btn.setMinimumSize(24, 24)
        self._mute_btn.setAccessibleName(f"Mute channel {channel_index + 1}")
        self._update_mute_icon()
        self._mute_btn.clicked.connect(lambda checked=False: self._config.toggle_mute(self._ch))
        if is_windows() and self._hotkey_config is not None:
            self._mute_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self._mute_btn.customContextMenuRequested.connect(self._on_mute_context_menu)
        self._refresh_mute_tooltip()

        # ── Level label ────────────────────────────────────────────────
        self._level_label = QLabel("—")
        self._level_label.setObjectName("pct_label")
        self._level_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        small = self._level_label.font()
        small.setPointSize(max(9, small.pointSize()))
        small.setWeight(QFont.Weight.DemiBold)
        self._level_label.setFont(small)

        # Reduced opacity applied later during update_accent_colors

        # ── Slider ─────────────────────────────────────────────────────
        self._slider = _Fader()
        self._slider.setAccessibleName(f"Volume channel {channel_index + 1}")
        self._slider.setRange(0, 100)
        self._knob = _VolumeDial()
        self._knob.setAccessibleName(f"Volume channel {channel_index + 1}")
        self._knob.setRange(0, 100)
        self._knob.setFixedSize(72, 72)

        # Initial volume sync from config
        init_vol = self._config.get_channel_volume(self._ch)
        self._slider.valueChanged.connect(self._on_slider_changed)
        self._knob.valueChanged.connect(self._on_slider_changed)

        # Explicitly set initial volume to update label AND slider
        self.set_volume(init_vol)

        default_label = f"MIDI {channel_index + 1}" if self.is_midi_channel else f"CH {channel_index + 1}"
        label_text = self._config.get_channel_label(channel_index) or default_label
        self._ch_label = _EditableChannelLabel(label_text)
        self._ch_label.setObjectName("ch_label")
        self._ch_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self._ch_label.edit_requested.connect(self._edit_label)
        self._ch_label.select_requested.connect(
            lambda mods: self.strip_clicked.emit(self._ch, mods)
        )
        tiny = self._ch_label.font()
        tiny.setBold(True)
        self._ch_label.setFont(tiny)

        # Accent palette applied later during update_accent_colors

        self._sep = _ChannelReorderGrip(channel_index)
        self._reorder_animation: QPropertyAnimation | None = None

        # ── Gain unsupported badge (hidden until capability_changed fires) ──
        self._gain_unsupported_badge = QLabel("⚠ Vol. ctrl unavailable")
        self._gain_unsupported_badge.setObjectName("gain_unsupported_badge")
        self._gain_unsupported_badge.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self._gain_unsupported_badge.setToolTip(
            "Volume control unavailable\n"
            "(PipeWire gain node not available in this runtime)"
        )
        badge_font = self._gain_unsupported_badge.font()
        badge_font.setPointSize(7)
        self._gain_unsupported_badge.setFont(badge_font)
        self._gain_unsupported_badge.setStyleSheet("color: orange; font-weight: bold;")
        self._gain_unsupported_badge.setWordWrap(True)
        self._gain_unsupported_badge.setVisible(False)

        # ── App list / HW Selection display ────────────────────────────
        self._app_list_widget = QWidget()
        self._app_list_widget.setObjectName("app_list_widget")
        self._app_list_layout = QVBoxLayout(self._app_list_widget)
        self._app_list_layout.setContentsMargins(0, 0, 0, 0)
        self._app_list_layout.setSpacing(2)

        self._app_list_scroll = QScrollArea()
        self._app_list_scroll.setWidgetResizable(True)
        self._app_list_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._app_list_scroll.viewport().setAutoFillBackground(False)
        self._app_list_scroll.setStyleSheet("QScrollArea, #app_list_widget { background: transparent; }")
        self._app_list_scroll.setFixedHeight(90)
        self._app_list_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._app_list_scroll.setWidget(self._app_list_widget)

        # ── Add-stream / Add-HW button ─────────────────────────────────
        self._add_btn = QPushButton()
        self._add_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._target_menu = QMenu(self._add_btn)
        self._target_menu.aboutToShow.connect(self._populate_target_menu)
        self._add_btn.setMenu(self._target_menu)

        self._options_btn = QToolButton()
        self._options_btn.setText("Options")
        self._options_btn.setAccessibleName(f"Channel options for channel {channel_index + 1}")
        self._options_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._options_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._options_menu = QMenu(self._options_btn)
        self._options_menu.aboutToShow.connect(self._rebuild_options_menu)
        self._options_btn.setMenu(self._options_menu)

        self._invert_action = QAction("Invert fader", self)
        self._invert_action.setCheckable(True)
        self._invert_action.setChecked(self._config.get_effective_inversion(channel_index))
        self._invert_action.triggered.connect(self._on_invert_toggled)

        self._vsink_action = QAction("V-Sink", self)
        self._vsink_action.setCheckable(True)
        self._vsink_action.triggered.connect(self._on_vsink_toggled)
        self._options_menu.setToolTipsVisible(True)
        backend_v_sink_supported = getattr(self._backend, "v_sink_supported", True)
        if not isinstance(backend_v_sink_supported, bool):
            backend_v_sink_supported = True
        self.set_v_sink_supported(
            backend_v_sink_supported,
            getattr(self._backend, "v_sink_capability_reason", ""),
        )

        self._update_target_summary()

        # ── Setup size policies for consistency ───────────────────────
        sp_scroll = self._app_list_scroll.sizePolicy()
        sp_scroll.setRetainSizeWhenHidden(True)
        self._app_list_scroll.setSizePolicy(sp_scroll)

        sp_add = self._add_btn.sizePolicy()
        sp_add.setRetainSizeWhenHidden(True)
        self._add_btn.setSizePolicy(sp_add)

        # ── Root layout ────────────────────────────────────────────────
        layout = QVBoxLayout(self)
        layout.setContentsMargins(3, 2, 3, 2)
        layout.setSpacing(1)
        layout.addWidget(self._sep)

        self._level_row = QHBoxLayout()
        self._level_row.setContentsMargins(0, 0, 0, 0)
        self._level_row.setSpacing(2)
        self._level_row.addStretch(1)
        self._level_row.addWidget(self._mute_btn)
        self._level_row.addWidget(self._level_label)
        self._level_row.addStretch(1)
        layout.addLayout(self._level_row)
        self._fader_scale = _FaderScale(self._slider)
        self._fader_box = QWidget()
        self._fader_box.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        fader_row = QHBoxLayout(self._fader_box)
        fader_row.setContentsMargins(0, 0, 0, 0)
        fader_row.setSpacing(0)
        fader_row.addStretch(1)
        fader_row.addWidget(self._fader_scale)
        fader_row.addWidget(self._slider)
        # Mirror the scale width so the fader stays centred in the strip.
        fader_row.addSpacing(self._fader_scale.width())
        fader_row.addStretch(1)
        layout.addWidget(self._fader_box, 1)
        self._knob_box = QWidget()
        self._knob_box.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        knob_row = QHBoxLayout(self._knob_box)
        knob_row.setContentsMargins(0, 0, 0, 0)
        knob_row.addStretch(1)
        knob_row.addWidget(self._knob)
        knob_row.addStretch(1)
        layout.addWidget(self._knob_box)
        self._knob_box.hide()
        layout.addWidget(self._gain_unsupported_badge)
        layout.addWidget(self._ch_label)

        self._app_list_scroll.setParent(self)
        self._app_list_scroll.hide()
        layout.addWidget(self._add_btn)
        layout.addWidget(self._options_btn)

        self._media_learn_btn = None
        # ── MIDI UI Elements (Bottom) ──────────────────────────────────
        if self._show_midi_bindings:
            self._learn_btn = QToolButton()
            self._learn_btn.setIcon(_midi_edit_icon("media-record"))
            _style_midi_edit_button(self._learn_btn)
            self._learn_btn.setCheckable(True)
            self._learn_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self._learn_btn.setMinimumHeight(24)
            self._learn_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
            self._learn_btn.setIconSize(QSize(14, 14))
            self._learn_btn.setStyleSheet("QToolButton { padding: 1px 2px; }")

            # Initial text: show current CC if assigned
            current_cc = self._config.get_midi_cc(self._ch)
            self._set_midi_button_binding(
                self._learn_btn,
                "Volume",
                self._config.get_midi_channel(self._ch),
                current_cc,
            )
            self._vol_midi_menu = QMenu(self._learn_btn)
            self._learn_btn.setMenu(self._vol_midi_menu)
            self._vol_midi_menu.aboutToShow.connect(self._rebuild_vol_midi_menu)
            self._learn_btn.clicked.connect(self._on_learn_clicked)

            self._mute_learn_btn = QToolButton()
            self._mute_learn_btn.setIcon(_midi_edit_icon("audio-volume-muted"))
            _style_midi_edit_button(self._mute_learn_btn)
            self._mute_learn_btn.setCheckable(True)
            self._mute_learn_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self._mute_learn_btn.setMinimumHeight(24)
            self._mute_learn_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
            self._mute_learn_btn.setIconSize(QSize(14, 14))
            self._mute_learn_btn.setStyleSheet("QToolButton { padding: 1px 2px; }")
            current_mute_cc = self._config.get_midi_mute_cc(self._ch)
            self._set_midi_button_binding(
                self._mute_learn_btn,
                "Mute",
                self._config.get_midi_mute_channel(self._ch),
                current_mute_cc,
            )
            self._mute_midi_menu = QMenu(self._mute_learn_btn)
            self._mute_learn_btn.setMenu(self._mute_midi_menu)
            self._mute_midi_menu.aboutToShow.connect(self._rebuild_mute_midi_menu)
            self._mute_learn_btn.clicked.connect(self._on_mute_learn_clicked)
            self._mute_midi_menu = QMenu(self._mute_learn_btn)
            self._mute_midi_menu.aboutToShow.connect(self._rebuild_mute_midi_menu)
            self._mute_learn_btn.setMenu(self._mute_midi_menu)
            self._refresh_mute_learn_label()

            midi_controls_layout = QVBoxLayout()
            midi_controls_layout.setContentsMargins(0, 2, 0, 0)
            midi_controls_layout.setSpacing(2)
            midi_controls_layout.addWidget(self._learn_btn)
            midi_controls_layout.addWidget(self._mute_learn_btn)
            if getattr(self._config, "supports_media_binding", not is_windows()):
                self._media_learn_btn = MediaBindingButton(self._config, self._ch, self)
                midi_controls_layout.addWidget(self._media_learn_btn)
            layout.addLayout(midi_controls_layout)

            self._learn_btn.setVisible(False)
            self._mute_learn_btn.setVisible(False)
            if self._media_learn_btn is not None:
                self._media_learn_btn.setVisible(False)

        layout.addStretch()
        self._restore_width_constraints()
        self._update_minimum_height()

        self.refresh_theme()
        self._refresh_app_list()

    @_slot_guard
    def _rebuild_options_menu(self) -> None:
        menu = self._options_menu
        menu.clear()
        self._invert_action.setChecked(self._config.get_effective_inversion(self._ch))
        menu.addAction(self._invert_action)
        self.set_v_sink_supported(
            self._v_sink_supported, getattr(self._backend, "v_sink_capability_reason", "")
        )
        menu.addAction(self._vsink_action)
        for name in self._config.get_app_names(self._ch):
            if name.lower() not in {"system master", "other apps"}:
                pause = _menu_action(menu, f"Pause routing: {name}")
                pause.setCheckable(True)
                pause.setChecked(self._config.is_app_routing_paused(self._ch, name))
                pause.triggered.connect(
                    lambda checked, app=name: self._on_app_routing_pause_toggled(app, checked)
                )
        menu.addSeparator()
        for text, step in (("Move earlier", -1), ("Move later", 1)):
            _menu_action(menu, text).triggered.connect(
                lambda _checked=False, direction=step: self._sep.move_requested.emit(self._ch, direction)
            )

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        if event is None:
            return
        if event.button() == Qt.MouseButton.LeftButton:
            # Unused strip space selects; reordering is reserved for the drag handle.
            self.strip_clicked.emit(self._ch, event.modifiers().value)
            event.accept()
            return
        super().mousePressEvent(event)

    @_slot_guard
    def _edit_label(self, checked: bool = False) -> None:
        current_color = self._config.get_channel_background_color(self._ch)
        colors_supported = bool(self._config.supports_channel_colors)
        dialog = _ChannelLabelDialog(self._ch_label.fullText(), current_color, colors_supported, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        name = dialog.name()
        if name and name != self._ch_label.fullText():
            self._on_rename(name)
        if colors_supported and dialog.color() != current_color:
            self._config.set_channel_background_color(self._ch, dialog.color())
            self.refresh_theme()

    @staticmethod
    def _set_midi_button_binding(
        button: QToolButton,
        kind: str,
        midi_channel: int,
        cc: int | None,
    ) -> None:
        description = _describe_midi_binding(kind, midi_channel, cc)
        button.setText(_format_midi_binding(midi_channel, cc, "—"))
        button.setAccessibleName(description)
        button.setToolTip(
            f"{description}.\n"
            f"Click to learn the {kind.lower()} CC; use the arrow to select MIDI channel 1-16 "
            "or clear this mapping."
        )

    def _restore_width_constraints(self) -> None:
        # Keep strips font-relative and independent of long assignment/binding labels.
        # Those labels elide or use compact notation, while overflow remains scrollable.
        margins = self.layout().contentsMargins()
        horizontal_margins = margins.left() + margins.right()
        control_widths = [
            self.fontMetrics().horizontalAdvance("MMMMMMM"),
            2 * self._fader_scale.width() + self._slider.width() + horizontal_margins,
            self._mute_btn.minimumSizeHint().width()
            + self._level_label.fontMetrics().horizontalAdvance("100 %")
            + self._level_row.spacing() + horizontal_margins,
        ]
        if self._show_midi_bindings:
            for button in (self._learn_btn, self._mute_learn_btn):
                option = QStyleOptionToolButton()
                button.initStyleOption(option)
                menu_rect = button.style().subControlRect(
                    QStyle.ComplexControl.CC_ToolButton, option,
                    QStyle.SubControl.SC_ToolButtonMenu, button,
                )
                content_width = (
                    button.fontMetrics().horizontalAdvance(button.text())
                    + button.iconSize().width() + menu_rect.width()
                    + 8  # Icon/text gap and horizontal button padding.
                )
                control_widths.append(max(button.minimumSizeHint().width(), content_width) + horizontal_margins)
        self._normal_min_width = max(control_widths)
        self._normal_max_width = self._normal_min_width
        self.setFixedWidth(self._normal_min_width)

    def _update_minimum_height(self) -> None:
        layout = self.layout()
        if layout is None:
            return
        layout.activate()
        height = layout.minimumSize().height()
        if height != self.minimumHeight():
            self.setMinimumHeight(height)
            self.minimum_height_changed.emit()

    @_slot_guard
    def _rebuild_vol_midi_menu(self) -> None:
        self._vol_midi_menu.clear()
        clear = self._vol_midi_menu.addAction("Clear")
        assert clear is not None
        clear.triggered.connect(self._clear_vol_midi_cc)
        self._vol_midi_menu.addSeparator()
        current = self._config.get_midi_channel(self._ch)
        for display_channel in range(1, 17):
            action = self._vol_midi_menu.addAction(f"MIDI channel {display_channel}")
            action.setCheckable(True)
            action.setChecked(display_channel - 1 == current)
            action.triggered.connect(
                lambda _checked=False, value=display_channel - 1: self._set_vol_midi_channel(value)
            )

    @_slot_guard
    def _rebuild_mute_midi_menu(self) -> None:
        self._mute_midi_menu.clear()
        clear = self._mute_midi_menu.addAction("Clear")
        assert clear is not None
        clear.triggered.connect(self._clear_mute_midi_cc)
        self._mute_midi_menu.addSeparator()
        current = self._config.get_midi_mute_channel(self._ch)
        for display_channel in range(1, 17):
            action = self._mute_midi_menu.addAction(f"MIDI channel {display_channel}")
            action.setCheckable(True)
            action.setChecked(display_channel - 1 == current)
            action.triggered.connect(
                lambda _checked=False, value=display_channel - 1: self._set_mute_midi_channel(value)
            )

    @_slot_guard
    def _clear_vol_midi_cc(self, checked: bool = False) -> None:
        self._learn_btn.setChecked(False)
        self._config.set_midi_cc(self._ch, None)
        self._on_learn_clicked(False)

    @_slot_guard
    def _clear_mute_midi_cc(self, checked: bool = False) -> None:
        self._mute_learn_btn.setChecked(False)
        self._config.set_midi_mute_cc(self._ch, None)
        self._on_mute_learn_clicked(False)

    @_slot_guard
    def _set_vol_midi_channel(self, midi_channel: int) -> None:
        self._config.set_midi_channel(self._ch, midi_channel)
        self._refresh_vol_learn_label()

    @_slot_guard
    def _set_mute_midi_channel(self, midi_channel: int) -> None:
        self._config.set_midi_mute_channel(self._ch, midi_channel)
        self._refresh_mute_learn_label()

    def _refresh_vol_learn_label(self) -> None:
        self._set_midi_button_binding(
            self._learn_btn,
            "Volume",
            self._config.get_midi_channel(self._ch),
            self._config.get_midi_cc(self._ch),
        )

    def _refresh_mute_learn_label(self) -> None:
        self._set_midi_button_binding(
            self._mute_learn_btn,
            "Mute",
            self._config.get_midi_mute_channel(self._ch),
            self._config.get_midi_mute_cc(self._ch),
        )

    @_slot_guard
    def _on_learn_clicked(self, checked: bool) -> None:
        if checked:
            self._learn_btn.setText("Cancel")
            self._learn_btn.setAccessibleName("Cancel volume MIDI learn")
            # Visual feedback that we're listening
            pal = self._learn_btn.palette()
            pal.setColor(QPalette.ColorRole.ButtonText, QColor("red"))
            self._learn_btn.setPalette(pal)
            logger.debug("Channel %d entering MIDI Learn mode", self._ch)
        else:
            self._refresh_vol_learn_label()
            self._learn_btn.setPalette(QApplication.palette())

    def update_midi_cc(self, cc_number: int, midi_channel: int = 0) -> None:
        """Update the button text to show the newly assigned CC and uncheck."""
        self._learn_btn.setChecked(False)
        if self._config.is_remote:
            self._refresh_vol_learn_label()
        else:
            self._set_midi_button_binding(self._learn_btn, "Volume", midi_channel, cc_number)
        self._learn_btn.setPalette(QApplication.palette())
        logger.debug("Channel %d MIDI M%d/CC%d updated", self._ch, midi_channel + 1, cc_number)

    @_slot_guard
    def _on_mute_learn_clicked(self, checked: bool) -> None:
        if checked:
            self._mute_learn_btn.setText("Cancel")
            self._mute_learn_btn.setAccessibleName("Cancel mute MIDI learn")
            pal = self._mute_learn_btn.palette()
            pal.setColor(QPalette.ColorRole.ButtonText, QColor("red"))
            self._mute_learn_btn.setPalette(pal)
            logger.debug("Channel %d entering Mute CC Learn mode", self._ch)
        else:
            self._refresh_mute_learn_label()
            self._mute_learn_btn.setPalette(QApplication.palette())

    def update_midi_mute_cc(self, cc_number: int, midi_channel: int = 0) -> None:
        """Update the mute-CC button text after a successful learn."""
        self._mute_learn_btn.setChecked(False)
        if self._config.is_remote:
            self._refresh_mute_learn_label()
        else:
            self._set_midi_button_binding(self._mute_learn_btn, "Mute", midi_channel, cc_number)
        self._mute_learn_btn.setPalette(QApplication.palette())
        logger.debug("Channel %d Mute M%d/CC%d updated", self._ch, midi_channel + 1, cc_number)

    def set_edit_mode(self, visible: bool) -> None:
        """Show or hide the per-channel MIDI binding buttons."""
        if not self._show_midi_bindings:
            return
        self._edit_mode = visible
        controls_visible = visible and not self._compact_mode
        self._learn_btn.setVisible(controls_visible)
        self._mute_learn_btn.setVisible(controls_visible)
        if self._media_learn_btn is not None:
            self._media_learn_btn.setVisible(controls_visible)
        self._update_minimum_height()

    def set_compact_mode(self, compact: bool) -> None:
        """Hide app list and controls below the separator; separator stays visible."""
        self._compact_mode = compact
        # Freeze width so fader spacing doesn't change when app list is hidden
        if compact:
            self.setFixedWidth(self.width())
        else:
            self._restore_width_constraints()

        # Reserve space for the selection border in both layouts.
        self.layout().setContentsMargins(3, 2, 3, 2)

        self._sep.setVisible(True)
        self._app_list_scroll.hide()
        self._refresh_app_list()
        if self._show_midi_bindings:
            controls_visible = self._edit_mode and not compact
            self._learn_btn.setVisible(controls_visible)
            self._mute_learn_btn.setVisible(controls_visible)
            if self._media_learn_btn is not None:
                self._media_learn_btn.setVisible(controls_visible)
        self._update_minimum_height()

    def set_setup_controls_visible(self, visible: bool) -> None:
        """Show or hide the assignment and Options controls outside Edit Channels."""
        self._setup_controls_visible = visible
        self._apply_setup_controls_visibility()
        self._update_minimum_height()

    def _apply_setup_controls_visibility(self) -> None:
        shown = self._setup_controls_visible and not self._compact_mode
        _SPECIAL = ("system master", "other apps")
        has_special = any(n.lower() in _SPECIAL for n in self._config.get_app_names(self._ch))
        is_hw = self._config.get_channel_mode(self._ch) == "hardware"
        # Hidden controls keep their slot only while other strips can show theirs, so columns stay aligned.
        for widget in (self._add_btn, self._options_btn):
            sp = widget.sizePolicy()
            sp.setRetainSizeWhenHidden(shown)
            widget.setSizePolicy(sp)
        self._add_btn.setVisible(shown)
        self._options_btn.setVisible(shown)
        self._vsink_action.setVisible(not has_special and not is_hw and not is_windows())

    @property
    def channel_index(self) -> int:
        """Zero-based index of this channel."""
        return self._ch

    def set_selected(self, selected: bool) -> None:
        """Highlight or de-highlight this strip as part of a multi-selection."""
        self._selected = selected
        self.update()

    def paintEvent(self, event: QPaintEvent | None) -> None:
        super().paintEvent(event)
        if self._selected:
            background = self._display_background_color()
            color = QColor(background) if background else QApplication.palette().color(QPalette.ColorRole.Highlight)
            painter = QPainter(self)
            painter.setPen(QPen(color, 2))
            painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 3, 3)

    def is_waiting_for_volume_learn(self) -> bool:
        """Return True if the volume Learn button is active."""
        return self._show_midi_bindings and self._learn_btn.isChecked()

    def is_waiting_for_mute_learn(self) -> bool:
        """Return True if the Mute-CC Learn button is active."""
        return self._show_midi_bindings and self._mute_learn_btn.isChecked()

    def is_waiting_for_midi(self) -> bool:
        """Return True if any Learn button is active (used for connection-reset)."""
        return (self.is_waiting_for_volume_learn() or self.is_waiting_for_mute_learn()
                or bool(self._media_learn_btn and self._media_learn_btn.isChecked()))

    def cancel_learn(self) -> None:
        """Cancel any active MIDI learn without assigning a CC."""
        if self._mute_hotkey_learning:
            self.set_mute_hotkey_learning(False)
        if not self._show_midi_bindings:
            return
        if self._media_learn_btn is not None:
            self._media_learn_btn.cancel_learn()
        if self._learn_btn.isChecked():
            self._learn_btn.setChecked(False)
            self._on_learn_clicked(False)
        if self._mute_learn_btn.isChecked():
            self._mute_learn_btn.setChecked(False)
            self._on_mute_learn_clicked(False)

    def start_volume_learn(self) -> None:
        """Enter volume MIDI-CC learn mode programmatically (for bulk learn)."""
        if not self._show_midi_bindings or self._learn_btn.isChecked():
            return
        self._learn_btn.setChecked(True)
        self._on_learn_clicked(True)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_volume(self, volume: float) -> None:
        if getattr(self, "_crossfader_control", False):
            return
        pct = int(volume * 100)
        if self._slider.value() != pct or self._knob.value() != pct:
            logger.debug(
                "Channel UI volume update suppressed user command: channel=%d source=programmatic value=%d",
                self._ch,
                pct,
            )
        slider_blocker = QSignalBlocker(self._slider)
        knob_blocker = QSignalBlocker(self._knob)
        self._slider.setValue(pct)
        self._knob.setValue(pct)
        suffix = " ..." if self._config.is_pending(self._config.control_key(self._ch, "volume")) else ""
        self._level_label.setText(f"{pct} %{suffix}")
        del slider_blocker
        del knob_blocker

    def set_knob_view(self, enabled: bool) -> None:
        """Switch between the existing fader and the rotary channel control."""
        self._fader_box.setVisible(not enabled)
        self._knob_box.setVisible(enabled)

    def _set_volume_controls_enabled(self, enabled: bool) -> None:
        self._slider.setEnabled(enabled)
        self._knob.setEnabled(enabled)

    def _set_volume_controls_tooltip(self, text: str) -> None:
        self._slider.setToolTip(text)
        self._knob.setToolTip(text)

    @pyqtSlot(int)
    @_slot_guard
    def _on_slider_changed(self, value: int) -> None:
        """Apply a genuine mouse, keyboard, or accessibility slider edit."""
        if self._crossfader_control:
            return
        other_control = self._slider if self.sender() is self._knob else self._knob
        blocker = QSignalBlocker(other_control)
        other_control.setValue(value)
        del blocker
        self.warn_if_unmapped()
        vol_float = value / 100.0
        logger.debug(
            "Channel UI volume command: channel=%d source=user_interaction value=%d remote=%s",
            self._ch,
            value,
            self._config.is_remote,
        )
        if self._config.is_remote:
            self.set_volume(self._config.get_channel_volume(self._ch))
        else:
            self._level_label.setText(f"{value} %")
        self._config.set_channel_volume(self._ch, vol_float)

    @pyqtSlot(str, bool)
    def _on_pending_changed(self, control_key: str, pending: bool) -> None:
        key_for = getattr(self._config, "control_key", None)
        if not callable(key_for):
            return
        controls = {
            key_for(self._ch, "volume"): self._level_label,
            key_for(self._ch, "mute"): self._mute_btn,
            key_for(self._ch, "label"): self._ch_label,
            key_for(self._ch, "mode"): self._add_btn,
            key_for(self._ch, "mappings"): self._add_btn,
            key_for(self._ch, "hardware"): self._add_btn,
            key_for(self._ch, "inverted"): self._invert_action,
            key_for(self._ch, "v-sink"): self._vsink_action,
            key_for(self._ch, "volume-midi"): getattr(self, "_learn_btn", None),
            key_for(self._ch, "mute-midi"): getattr(self, "_mute_learn_btn", None),
            key_for(self._ch, "media-midi"): self._media_learn_btn,
        }
        control = controls.get(control_key)
        if control is None:
            return
        if control is self._vsink_action:
            self.set_v_sink_supported(
                self._v_sink_supported, getattr(self._backend, "v_sink_capability_reason", "")
            )
            return
        if control is self._level_label:
            current = self._level_label.text().removesuffix(" ...")
            self._level_label.setText(f"{current} ..." if pending else current)
        else:
            if control is self._add_btn:
                pending = any(
                    self._config.is_pending(key_for(self._ch, field))
                    for field in ("mode", "mappings", "hardware")
                )
            control.setEnabled(not pending)
            if self._config.is_remote and not self._remote_editable:
                control.setEnabled(False)

    def set_mute_state(self, is_muted: bool) -> None:
        self._muted = is_muted
        self._mute_btn.setAccessibleName(f"{'Unmute' if is_muted else 'Mute'} channel {self._ch + 1}")
        font = self._level_label.font()
        font.setStrikeOut(is_muted)
        self._level_label.setFont(font)
        self._update_mute_icon()
        self._apply_slider_style()
        if is_muted:
            self._set_volume_controls_enabled(False)
        else:
            self._set_volume_controls_enabled(
                self._gain_control_supported and self._remote_editable and not self._crossfader_control
            )

    def _update_mute_icon(self) -> None:
        name = "audio-volume-muted" if self._muted else "audio-volume-high"
        standard = QStyle.StandardPixmap.SP_MediaVolumeMuted if self._muted else QStyle.StandardPixmap.SP_MediaVolume
        style = self.style()
        assert style is not None
        icon = QIcon.fromTheme(name, style.standardIcon(standard))
        self._mute_btn.setIcon(icon)

    def set_gain_control_supported(self, supported: bool) -> None:
        """Reflect whether the effective audio backend can apply channel gain."""
        self._gain_control_supported = supported
        self._gain_unsupported_badge.setVisible(not supported)
        if not supported:
            self._set_volume_controls_enabled(False)
            self._set_volume_controls_tooltip(
                "Volume control unavailable "
                "(no usable gain backend in this runtime)"
            )
        else:
            # Only re-enable if not currently muted; mute state takes precedence.
            if not self._muted:
                self._set_volume_controls_enabled(self._remote_editable and not self._crossfader_control)
            self._set_volume_controls_tooltip("")
        self._update_minimum_height()

    def set_v_sink_supported(self, supported: bool, reason: str = "") -> None:
        """Enable V-Sink actions only when the effective backend can honor them."""
        self._v_sink_supported = supported
        saved_enabled = self._config.is_v_sink_enabled(self._ch)
        self._vsink_action.setChecked(saved_enabled)
        key_for = getattr(self._config, "control_key", None)
        pending = callable(key_for) and self._config.is_pending(key_for(self._ch, "v-sink"))
        self._vsink_action.setEnabled(
            supported and self._remote_editable and not self._crossfader_control and not pending
        )
        if supported:
            self._vsink_action.setToolTip("Route audio through a NativMix virtual sink.")
        else:
            detail = reason or "The effective routing owner does not support NativMix V-Sinks."
            self._vsink_action.setToolTip(
                f"{detail}\nThe saved preference is preserved for a usable NativMix owner."
            )
        self._update_minimum_height()

    def set_remote_editable(self, editable: bool) -> None:
        """Gate receiver-owned edits while leaving canonical values visible."""
        if not self._config.is_remote:
            return
        self._remote_editable = editable
        for control in (
            self._mute_btn,
            self._ch_label,
            self._sep,
            self._add_btn,
            self._options_btn,
            self._invert_action,
        ):
            control.setEnabled(editable)
        self._set_volume_controls_enabled(editable and self._gain_control_supported and not self._muted)
        self.set_v_sink_supported(
            self._v_sink_supported, getattr(self._backend, "v_sink_capability_reason", "")
        )
        if self._show_midi_bindings:
            self._learn_btn.setEnabled(editable)
            self._mute_learn_btn.setEnabled(editable)
        if self._media_learn_btn is not None:
            self._media_learn_btn.setEnabled(editable)
        for index in range(self._app_list_layout.count()):
            item = self._app_list_layout.itemAt(index)
            row = item.widget() if item is not None else None
            if row is not None:
                row.setEnabled(editable)
        detail = "" if editable else "Receiver editing is disabled; this value is read-only."
        if detail:
            self._learn_btn.setToolTip(detail)
            self._mute_learn_btn.setToolTip(detail)
        elif self._show_midi_bindings:
            self._refresh_vol_learn_label()
            self._refresh_mute_learn_label()

    def _refresh_mute_tooltip(self) -> None:
        if self._mute_hotkey_learning:
            self._mute_btn.setToolTip("Press a key for mute hotkey… (Esc cancels)")
            return
        lines = ["Toggle mute."]
        if is_windows() and self._hotkey_config is not None:
            lines.append("Right-click to learn a Windows hotkey.")
            hk = self._hotkey_config.get_mute_hotkey(self._ch)
            if hk:
                lines.append(f"Hotkey: {hk}")
        self._mute_btn.setToolTip("\n".join(lines))

    @_slot_guard
    def _on_mute_context_menu(self, pos) -> None:
        if not is_windows() or self._hotkey_config is None:
            return
        menu = QMenu(self)
        learn = menu.addAction("Learn hotkey…")
        clear = menu.addAction("Clear hotkey")
        clear.setEnabled(bool(self._hotkey_config.get_mute_hotkey(self._ch)))
        chosen = menu.exec(self._mute_btn.mapToGlobal(pos))
        if chosen is learn:
            self._mute_hotkey_learning = True
            self._refresh_mute_tooltip()
            self.mute_hotkey_learn_requested.emit(self._ch)
        elif chosen is clear:
            self._hotkey_config.set_mute_hotkey(self._ch, None)
            self._mute_hotkey_learning = False
            self._refresh_mute_tooltip()
            self.mute_hotkey_changed.emit()

    def set_mute_hotkey_learning(self, active: bool) -> None:
        self._mute_hotkey_learning = bool(active)
        self._refresh_mute_tooltip()

    def refresh(self) -> None:
        default_label = f"MIDI {self._ch + 1}" if self.is_midi_channel else f"CH {self._ch + 1}"
        label = self._config.get_channel_label(self._ch) or default_label
        if self._ch_label.fullText() != label:
            self._ch_label.setText(label)
        if self._display_background_color() != self._applied_background_color:
            self.update_dynamic_styles()
        self._refresh_app_list()
        self.set_v_sink_supported(
            self._v_sink_supported, getattr(self._backend, "v_sink_capability_reason", "")
        )
        self._invert_action.setChecked(self._config.get_effective_inversion(self._ch))
        self._refresh_mute_tooltip()
        if self._media_learn_btn is not None:
            self._media_learn_btn.refresh()
        if self._show_midi_bindings:
            self._refresh_vol_learn_label()
            self._refresh_mute_learn_label()

    def update_settings(self) -> None:
        if self._display_background_color() != self._applied_background_color:
            self.update_dynamic_styles()
        self._update_minimum_height()

    def set_show_mixer_colors(self, enabled: bool) -> None:
        self._show_mixer_colors = bool(enabled)
        self.update_dynamic_styles()

    def _display_background_color(self) -> str | None:
        return self._config.get_channel_background_color(self._ch) if self._show_mixer_colors else None

    def refresh_theme(self) -> None:
        """Tell the channel to redraw components for the new theme."""
        self.update_dynamic_styles()
        # _app_list_layout contains _AppRow widgets
        for i in range(self._app_list_layout.count()):
            item = self._app_list_layout.itemAt(i)
            if item and item.widget() and isinstance(item.widget(), _AppRow):
                item.widget().update_dynamic_styles()

    def update_dynamic_styles(self) -> None:
        """Apply dynamic stylesheets directly to the components to override stubborn Qt defaults."""
        palette = QApplication.palette()
        background = self._display_background_color()
        self.setPalette(palette)
        self.setAutoFillBackground(False)
        for control in self.findChildren(QAbstractButton):
            control.setPalette(palette)
        self._gain_unsupported_badge.setStyleSheet("color: orange; font-weight: bold;")
        self._update_mute_icon()

        # Prevent KDE from fading the accent color when the window loses focus
        for role in (
            QPalette.ColorRole.Highlight,
            QPalette.ColorRole.HighlightedText,
            QPalette.ColorRole.WindowText,
            QPalette.ColorRole.Button,
        ):
            palette.setColor(QPalette.ColorGroup.Inactive, role, palette.color(QPalette.ColorGroup.Active, role))

        self._slider.setPalette(palette)
        knob_palette = self._knob.palette()
        knob_palette.setColor(QPalette.ColorRole.Highlight, palette.color(QPalette.ColorRole.Highlight))
        self._knob.setPalette(knob_palette)

        fill_color = QColor(background) if background else palette.color(QPalette.ColorRole.Highlight)
        fill_hex = fill_color.name()
        # Use Button instead of Dark because Dark is not parsed by our KDE theme parser,
        # causing it to stay stuck on the previous theme's color!
        bg_hex = palette.color(QPalette.ColorRole.Button).name()
        text_color = palette.color(QPalette.ColorRole.WindowText)
        border_hex = f"rgba({text_color.red()}, {text_color.green()}, {text_color.blue()}, 50)"

        # 1. Sliders (Dynamic Theme Variables)
        # Use theme-compliant colors to prevent reverting to default blue when inactive.
        # The fill follows the name label color; the cap border is darker for contrast.
        slider_border_hex = fill_color.darker(150).name()
        self._slider_style_colors = (fill_hex, bg_hex, border_hex, slider_border_hex)
        knob_palette = self._knob.palette()
        knob_fill = bg_hex if self._muted or self._target_warning_active else fill_hex
        knob_palette.setColor(QPalette.ColorRole.Highlight, QColor(knob_fill))
        self._knob.setPalette(knob_palette)
        self._apply_slider_style()

        pal_lvl = self._level_label.palette()
        pal_lvl.setColor(QPalette.ColorRole.WindowText, palette.color(QPalette.ColorRole.WindowText))
        self._level_label.setPalette(pal_lvl)

        # 3. ToolButtons (Mute, Add) Inherit Global Hover
        # We only set specific properties here if needed.
        # 4. Re-apply selection highlight using the updated accent colour.
        self.set_selected(self._selected)
        self._applied_background_color = background

    def _apply_slider_style(self) -> None:
        """De-emphasize ineffective channels without muting or disabling their controls."""
        colors = self._slider_style_colors
        if colors is None:
            return
        fill_hex, bg_hex, border_hex, slider_border_hex = colors
        background = self._display_background_color()
        if self._target_warning_active:
            background = QApplication.palette().color(QPalette.ColorRole.Mid).name()
            slider_border_hex = background
        self._ch_label.set_colors(background, _label_foreground(background))
        level_fill = "transparent" if self._muted or self._target_warning_active else fill_hex
        slider_qss = f"""
        QSlider::groove:vertical {{
            background: {bg_hex};
            border: 1px solid {border_hex};
            width: {FADER_GROOVE_WIDTH}px;
            border-radius: 3px;
        }}
        QSlider::add-page:vertical {{
            background: {level_fill};
            border: 1px solid {border_hex};
            border-radius: 3px;
        }}
        QSlider::sub-page:vertical {{
            background: transparent;
        }}
        QSlider::handle:vertical {{
            background: {bg_hex};
            border: 1px solid {slider_border_hex};
            height: 12px;
            margin: 0 -{(FADER_HANDLE_WIDTH - FADER_GROOVE_WIDTH) // 2}px;
            border-radius: 1px;
        }}
        """
        self._slider.setStyleSheet(slider_qss)

    # ------------------------------------------------------------------
    # App list
    # ------------------------------------------------------------------

    def _refresh_app_list(self) -> None:
        while self._app_list_layout.count():
            item = self._app_list_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        unresolved = (
            self._config.get_unresolved_targets()
            if hasattr(self._config, "get_unresolved_targets")
            else set()
        )

        if self._config.get_channel_mode(self._ch) == "hardware":
            hw_id = self._config.get_hardware_id(self._ch)
            if hw_id:
                display_name = (
                    self._config.get_target_label(hw_id)
                    if hasattr(self._config, "get_target_label")
                    else hw_id.removeprefix("sink:").removeprefix("source:")
                )
                row = _AppRow(display_name, on_remove=self._remove_hw)
                if self._config.is_remote:
                    row.set_receiver_availability(self._config.is_target_available(hw_id, "hardware"))
                self._app_list_layout.addWidget(row)
        else:
            for name in self._config.get_app_names(self._ch):
                row = _AppRow(name, on_remove=lambda _=False, n=name: self._remove_app(n))
                if name.lower() not in {"system master", "other apps"}:
                    row.routing_pause_toggled.connect(self._on_app_routing_pause_toggled)
                    row.set_routing_paused(self._config.is_app_routing_paused(self._ch, name))
                if self._config.is_remote:
                    row.set_receiver_availability(self._config.is_target_available(name, "app"))
                else:
                    row.set_unresolved(name in unresolved)
                self._app_list_layout.addWidget(row)

        # Hide V-Sink for special pseudo-apps (System Master / Other Apps),
        # hardware mode, or when running on Windows (no PipeWire null-sinks).
        self._apply_setup_controls_visibility()
        self._update_target_summary()
        self._update_minimum_height()

    def _update_target_summary(self) -> None:
        is_hw = self._config.get_channel_mode(self._ch) == "hardware"
        key = self._config.get_hardware_id(self._ch)
        if is_hw:
            names = [self._config.get_target_label(key)] if key else []
        else:
            names = self._config.get_app_names(self._ch)
        self._refresh_mapping_warning()
        summary = " + ".join(names) or "App"
        self._add_btn.setText(self.fontMetrics().elidedText(summary, Qt.TextElideMode.ElideRight, self.width() - 20))
        self._add_btn.setAccessibleName(f"Assignments for channel {self._ch + 1}: {summary}")
        unresolved = (
            self._config.get_unresolved_targets()
            if hasattr(self._config, "get_unresolved_targets")
            else set()
        )
        if isinstance(self._config, RemoteMixerFacade):
            waiting = [
                name for name in names
                if not self._config.is_target_available(key or name if is_hw else name, "hardware" if is_hw else "app")
            ]
        else:
            waiting = [name for name in names if name in unresolved]
        detail = f"\nWaiting for: {', '.join(waiting)}. Saved assignments are preserved." if waiting else ""
        if "Other Apps" in names and self._other_app_names is not None:
            detail += "\nContains: " + (", ".join(self._other_app_names) or "No other apps active")
        self._add_btn.setToolTip(f"{summary}\nSelect apps or one audio device.{detail}")

    def _audio_target_warning(self) -> tuple[str, str, str] | None:
        if self._crossfader_control:
            return None
        mode = self._config.get_channel_mode(self._ch)
        hardware_id = self._config.get_hardware_id(self._ch)
        targets = ([hardware_id] if hardware_id else []) if mode == "hardware" else self._config.get_app_names(self._ch)
        if not targets:
            return (
                "No audio target",
                "",
                "controls no audio: no audio target assigned. "
                "Open Edit Channels and select an app or audio device.",
            )
        unavailable = [
            self._config.get_target_label(target) if mode == "hardware" else target
            for target in targets
            if self._config.is_target_available(target, mode) is False
        ]
        if not unavailable:
            return None
        return (
            "Audio target unavailable",
            ", ".join(unavailable),
            f"Audio target unavailable: {', '.join(unavailable)}. "
            "Reconnect the device or play audio in the app so it exposes an audio stream, "
            "or select another target in Edit Channels. "
            "Saved assignments are preserved.",
        )

    def _refresh_mapping_warning(self) -> tuple[str, str, str] | None:
        warning = self._audio_target_warning()
        if warning != self._pending_target_warning:
            self._target_warning_timer.stop()
            self._pending_target_warning = None
        if warning is None:
            self._last_unmapped_warning_at = None
        active = warning is not None and (
            warning[0] == "No audio target" or self._last_unmapped_warning_at is not None
        )
        if active != self._target_warning_active:
            self._target_warning_active = active
            self._apply_slider_style()
        return warning

    def warn_if_unmapped(self) -> None:
        """Report input on an unassigned or unavailable target without flooding logs."""
        warning = self._refresh_mapping_warning()
        if warning is None:
            return
        if warning[0] == "Audio target unavailable" and self._last_unmapped_warning_at is None:
            if not self._target_warning_timer.isActive():
                self._pending_target_warning = warning
                self._target_warning_timer.start()
            return
        self._show_mapping_warning(warning)

    @pyqtSlot()
    @_slot_guard
    def _confirm_target_warning(self) -> None:
        pending = self._pending_target_warning
        warning = self._refresh_mapping_warning()
        self._pending_target_warning = None
        if warning is not None and warning == pending:
            self._show_mapping_warning(warning)

    def _show_mapping_warning(self, warning: tuple[str, str, str]) -> None:
        if not self._target_warning_active:
            self._target_warning_active = True
            self._apply_slider_style()
        location = "Remote" if self._config.is_remote else "Local"
        identity = f"{location} channel {self._ch + 1} ({self._config.get_channel_label(self._ch) or 'unnamed'})"
        self.audio_target_warning.emit(f"{identity}: {warning[0]}", warning[1])
        now = time.monotonic()
        if self._last_unmapped_warning_at is None or now - self._last_unmapped_warning_at >= 5.0:
            self._last_unmapped_warning_at = now
            logger.warning(
                "%s channel %d (%s): %s",
                "Remote" if self._config.is_remote else "Local",
                self._ch + 1,
                self._config.get_channel_label(self._ch) or "unnamed",
                warning[2],
            )

    def update_unresolved_state(self, unresolved_targets: set) -> None:
        """
        Update the unresolved-target indicator on each _AppRow in this channel.

        Called when the backend emits ``unresolved_targets_changed`` so that the
        UI stays in sync without requiring a full list rebuild.
        """
        for i in range(self._app_list_layout.count()):
            item = self._app_list_layout.itemAt(i)
            if item and item.widget() and isinstance(item.widget(), _AppRow):
                row: _AppRow = item.widget()
                row.set_unresolved(row.app_name in unresolved_targets)
        self._update_target_summary()

    @pyqtSlot(str, bool)
    @_slot_guard
    def _on_app_routing_pause_toggled(self, app_name: str, paused: bool) -> None:
        self._config.set_app_routing_paused(self._ch, app_name, paused)
        if self._hotkey_config is not None:
            self._hotkey_config.save()
        self._refresh_app_list()

    def refresh_app_routing_styles(self) -> None:
        """Update routing-pause colors without rebuilding the whole list."""
        if self._config.get_channel_mode(self._ch) == "hardware":
            return
        for i in range(self._app_list_layout.count()):
            item = self._app_list_layout.itemAt(i)
            row = item.widget() if item else None
            if not isinstance(row, _AppRow):
                continue
            paused = self._config.is_app_routing_paused(self._ch, row.app_name)
            row.set_routing_paused(paused)

    def _remove_app(self, app_name: str) -> None:
        self._config.remove_app_name(self._ch, app_name)
        self._refresh_app_list()

    def _remove_hw(self, _=False) -> None:
        self._config.clear_hardware_target(self._ch)
        self._refresh_app_list()

    # ------------------------------------------------------------------
    # Stream / Hardware picker
    # ------------------------------------------------------------------

    def _open_picker(self, checked: bool = False) -> None:
        self._target_menu.exec(self._add_btn.mapToGlobal(self._add_btn.rect().bottomLeft()))

    @_slot_guard
    def _populate_target_menu(self) -> None:
        menu = self._target_menu
        menu.clear()
        picker = self._build_target_picker(menu)
        action = QWidgetAction(menu)
        action.setDefaultWidget(picker)
        menu.addAction(action)
        picker.applied.connect(lambda mode, keys: self._apply_target_selection(menu, mode, keys))
        window = self.window()
        if isinstance(window, MainWindow) and not self._config.is_remote:
            config = window._config
            if config.get_crossfader_enabled():
                menu.addSeparator()
                control = config.get_crossfader_usb_channel_index()
                if not self.is_midi_channel and config.input_mode in ("usb", "hybrid"):
                    label = "Clear crossfader control" if control == self._ch else "Use as crossfader control"
                    control_action = _menu_action(menu, label)
                    control_action.triggered.connect(
                        lambda _checked=False: window._set_crossfader_control(
                            None if control == self._ch else self._ch
                        )
                    )
                if control == self._ch:
                    picker.setEnabled(False)
                else:
                    sides = {i: config.get_cross_side(i) for i in range(config.num_channels)}
                    for side in ("a", "b"):
                        side_action = _menu_action(menu, f"Send to crossfader {side.upper()}")
                        side_action.setCheckable(True)
                        side_action.setChecked(sides[self._ch] == side)
                        side_action.setEnabled(channel_eligible_for_side(
                            side, self._ch, control_index=control, sides=sides,
                        ))
                        side_action.triggered.connect(
                            lambda _checked=False, s=side: window._on_crossfader_side_assignment_toggled(
                                s, self._ch, config.get_cross_side(self._ch) != s
                            )
                        )

    def _build_target_picker(self, parent: QWidget | None = None) -> _TargetPicker:
        mode = self._config.get_channel_mode(self._ch)
        hw = self._config.get_hardware_id(self._ch)
        names = self._config.get_app_names(self._ch)
        selected = {hw} if mode == "hardware" and hw else set(names) if mode == "app" else set()
        targets = [
            (item.key, item.label, category, item.available)
            for category in ("app", "hardware")
            for item in self._config.get_target_inventory(category)
        ]
        if self._config.is_remote and mode == "app":
            selected = {key for key, label, category, _available in targets if category == "app" and label in names}
        known = {(key, category) for key, _label, category, _available in targets}
        if not self._config.is_remote:
            for name in names:
                if (name, "app") not in known:
                    targets.append((name, name, "app", False))
            if hw and (hw, "hardware") not in known:
                targets.append((hw, self._config.get_target_label(hw), "hardware", False))
        return _TargetPicker(targets, mode, selected, not self._config.is_remote, parent)

    def _assignments_lost_on_mode_change(self, mode: str) -> str:
        """Describe the assignments that changing to *mode* would clear, or ``""``."""
        if mode == "hardware":
            parts = []
            if self._config.get_app_names(self._ch):
                parts.append("app assignments")
            if self._config.is_v_sink_enabled(self._ch):
                parts.append("V-Sink")
            return " and ".join(parts)
        hw = self._config.get_hardware_id(self._ch)
        return f"hardware target ({self._config.get_target_label(hw)})" if hw else ""

    @_slot_guard
    def _apply_target_selection(self, menu: QMenu, mode: str, keys: list[str]) -> None:
        if not self._remote_editable:
            menu.close()
            return
        try:
            if mode != self._config.get_channel_mode(self._ch):
                lost = self._assignments_lost_on_mode_change(mode)
                if lost and not _confirm_destructive(
                    self,
                    "Change channel target type",
                    f"Switching this channel to {'hardware' if mode == 'hardware' else 'app'} targets "
                    f"will remove its {lost}.",
                ):
                    menu.close()
                    return
                self._config.change_channel_mode(self._ch, mode)
            if mode == "app":
                self._config.set_mappings(self._ch, keys)
            elif keys:
                if keys[0] != self._config.get_hardware_id(self._ch):
                    self._config.toggle_hardware_target(self._ch, keys[0])
            else:
                self._config.clear_hardware_target(self._ch)
        except ValueError as exc:
            logger.warning("Could not apply channel assignments: %s", exc)
            QMessageBox.warning(self, "Channel assignments", str(exc))
            return
        menu.close()
        self._refresh_app_list()

    def _on_test_set_50_percent(self, checked: bool = False) -> None:
        """
        Temporary dev/test action: bypass debounce and channel-binding logic
        entirely and force-write 50% volume directly to whatever PW/PA stream
        currently matches this channel's mapped app names.  Used to quickly
        prove the backend write path (pw-cli/wpctl/pactl) is functioning
        without waiting on slider debounce or `_should_apply_volume` gating.
        """
        app_names = self._config.get_app_names(self._ch)
        if not app_names:
            logger.info("Test action: channel %d has no mapped apps — nothing to set", self._ch)
            return
        logger.info(
            "Test action: forcing 50%% volume on channel %d apps=%s (bypassing debounce/binding)",
            self._ch, app_names,
        )
        for name in app_names:
            if hasattr(self._backend, "_apply_volume_by_name"):
                self._backend._apply_volume_by_name(name, 0.5)

    def _on_rename(self, new_name: str) -> None:
        self._config.set_channel_label(self._ch, new_name)
        if not getattr(self._config, "is_remote", False):
            self._ch_label.setText(new_name)
            window = self.window()
            if isinstance(window, MainWindow):
                window.persist_active_profile_channels()
                window.refresh_crossfader_ui()

    # ------------------------------------------------------------------
    # Inversion
    # ------------------------------------------------------------------

    @pyqtSlot(bool)
    @_slot_guard
    def _on_invert_toggled(self, checked: bool) -> None:
        self._config.set_inverted(self._ch, checked)
        self._invert_action.setChecked(self._config.get_effective_inversion(self._ch))
        logger.debug("Channel %d inversion: %s", self._ch, checked)

    def set_other_apps_tooltip(self, names: list[str]) -> None:
        """Dynamically update the tooltip for the 'Other Apps' label."""
        self._other_app_names = list(names)
        self._update_target_summary()
        app_names = [n.lower() for n in self._config.get_app_names(self._ch)]
        if "other apps" not in app_names:
            return

        text = "Contains:\n• " + "\n• ".join(names) if names else "No other apps active"

        for i in range(self._app_list_layout.count()):
            item = self._app_list_layout.itemAt(i)
            if item and item.widget():
                widget = item.widget()
                if isinstance(widget, _AppRow) and widget.app_name.lower() == "other apps":
                    widget.set_name_tooltip(text)
                    self._set_volume_controls_tooltip(text)
                    break

    @pyqtSlot(bool)
    @_slot_guard
    def _on_vsink_toggled(self, checked: bool) -> None:
        if checked and not self._v_sink_supported:
            self.set_v_sink_supported(False, getattr(self._backend, "v_sink_capability_reason", ""))
            return
        self._config.set_v_sink_enabled(self._ch, checked)
        self.set_v_sink_supported(
            self._v_sink_supported, getattr(self._backend, "v_sink_capability_reason", "")
        )
        logger.debug("Channel %d V-Sink enabled: %s", self._ch, checked)


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------


class _VolumeWarningOverlay(QFrame):
    """A non-interactive OSD independent of the mixer's visibility."""

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setAutoFillBackground(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(10)
        self._title = QLabel()
        self._detail = QLabel()
        for label in (self._title, self._detail):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            layout.addWidget(label)
        title_font = self._title.font()
        title_font.setPointSize(18)
        title_font.setBold(True)
        self._title.setFont(title_font)
        detail_font = self._detail.font()
        detail_font.setPointSize(12)
        self._detail.setFont(detail_font)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(5000)
        self._timer.timeout.connect(self._expire)
        self._persistent_warning: tuple[str, str] | None = None
        self._persistent_screen: QScreen | None = None

    def _expire(self) -> None:
        logger.debug("Volume OSD expired: title=%r visible=%s", self._title.text(), self.isVisible())
        self._timer.stop()
        if self._persistent_warning is None:
            self.hide()
        else:
            screen = self._persistent_screen
            if screen not in QApplication.screens():
                screen = None
            self._show_warning(*self._persistent_warning, screen)

    def notify(self, title: str, detail: str, screen: QScreen | None = None) -> None:
        self._show_warning(title, detail, screen)
        self._timer.start()

    def set_persistent_warning(self, title: str, detail: str, screen: QScreen | None = None) -> None:
        warning = (title, detail)
        self._persistent_screen = screen
        if warning == self._persistent_warning:
            return
        self._persistent_warning = warning
        if not self._timer.isActive():
            self._show_warning(title, detail, screen)

    def clear_persistent_warning(self) -> None:
        if self._persistent_warning is None:
            return
        self._persistent_warning = None
        self._persistent_screen = None
        if not self._timer.isActive():
            self.hide()

    def _show_warning(self, title: str, detail: str, screen: QScreen | None = None) -> None:
        logger.debug(
            "Volume OSD update requested: previous=%r next=%r visible=%s remaining_ms=%d platform=%s",
            self._title.text(), title, self.isVisible(), self._timer.remainingTime(),
            QGuiApplication.platformName(),
        )
        self._title.setText(title)
        self._detail.setText(detail)
        self._detail.setVisible(bool(detail))
        self.setAccessibleName(title)
        self.setAccessibleDescription(detail)
        self.setPalette(QApplication.palette())
        screen = screen or QApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            self.setFixedWidth(min(560, area.width()))
            self.adjustSize()
            self.move(
                area.center().x() - self.width() // 2,
                area.bottom() - self.height() - min(80, area.height() // 10),
            )
        else:
            self.setFixedWidth(560)
            self.adjustSize()
        self.show()
        self.raise_()
        logger.debug(
            "Volume OSD update applied: title=%r visible=%s remaining_ms=%d geometry=%s",
            self._title.text(), self.isVisible(), self._timer.remainingTime(), self.geometry(),
        )


class MainWindow(QMainWindow):
    """
    NativMix main mixer window.

    Pure native Qt style – no QSS, no manual palette colors.
    Responds to KDE dark/light theme switches via QApplication.paletteChanged.
    """

    profile_switch_requested = pyqtSignal(str)  # profile_id
    delete_profile_requested = pyqtSignal(str)  # profile_id
    fader_display_synced = pyqtSignal()
    crossfader_reapply_requested = pyqtSignal()

    def __init__(
        self,
        config: ConfigManager,
        backend: AudioBackendBase,
        arduino_thread: ArduinoThread | None = None,
        midi_thread: MidiThread | None = None,
        profile_manager: ProfileManager | None = None,
        mixer_facade: MixerFacade | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._backend = backend
        self._arduino = arduino_thread
        self._midi = midi_thread
        self._profile_manager = profile_manager
        self._local_mixer = mixer_facade or LocalMixerFacade(
            config,
            profile_manager,
            backend,
            parent=self,
        )
        self._mixer = self._local_mixer
        self._channels: list[ChannelWidget] = []
        self._volume_warning_overlay = _VolumeWarningOverlay()
        self._controller_warning_targets: dict[str, str] = {}
        self._controller_availability: dict[str, bool] = {}
        self._controller_midi_generation = -1
        self._refresh_controller_warning_targets()
        config.settings_changed.connect(self._refresh_controller_warning_targets)
        self.destroyed.connect(self._volume_warning_overlay.deleteLater)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._volume_warning_overlay.hide)
        self._last_mode = self._config.input_mode
        self.settings = QSettings("nativmix", "GUI")
        self._show_window_decorations = self.settings.value("window/show_decorations", False, type=bool)
        frameless_geometry = self.settings.value("window/frameless_geometry")
        self._frameless_geometry = QRect(frameless_geometry) if isinstance(frameless_geometry, QRect) else None
        legacy_prevent_move_resize = self.settings.value("window/prevent_move_resize", False, type=bool)
        self._prevent_moving = self.settings.value("window/prevent_moving", legacy_prevent_move_resize, type=bool)
        self._prevent_resizing = False
        self._initial_prevent_resizing = self.settings.value(
            "window/prevent_resizing", legacy_prevent_move_resize, type=bool
        )
        self._unlocked_window_constraints: tuple[QSize, QSize] | None = None
        self._resize_lock_compact_mode: bool | None = None
        self._mute_hotkeys = None
        self._crossfader_midi_learning = False
        self._crossfader_learn_absorb_cc = False
        self._unassigned_midi_warning_times: dict[tuple[int, int], float] = {}
        self._crossfader_persist_timer = QTimer(self)
        self._crossfader_persist_timer.setSingleShot(True)
        self._crossfader_persist_timer.setInterval(500)
        self._crossfader_persist_timer.timeout.connect(self.persist_active_profile_channels)

        # Multi-select state
        self._selected_channels: set[int] = set()
        self._last_clicked_index: int = -1

        # Guard: set True while a show() is in flight to suppress spurious hide.
        self._show_requested: bool = False
        # Auto-hide only after the window has been active once since show.
        # Prevents tray-hide when Wayland never grants focus (Hyprland + Tool
        # windows) while startup deliberately skips requestActivate (COSMIC).
        self._armed_for_autohide: bool = False

        from nativmix.metadata import __app_name__, __version__

        self.setWindowTitle(f"{__app_name__} v{__version__}")
        # ── Window Flags ──
        # Tool is the correct type for accessory windows on all compositors
        # (KDE Wayland, COSMIC, X11).  Window|SkipTaskbarHint breaks mapping
        # on some Wayland compositors without a valid activation token.
        window_flags = Qt.WindowType.Tool
        if self._show_window_decorations:
            window_flags |= (
                Qt.WindowType.WindowTitleHint
                | Qt.WindowType.WindowSystemMenuHint
                | Qt.WindowType.WindowCloseButtonHint
            )
        else:
            window_flags |= Qt.WindowType.FramelessWindowHint
        self.setWindowFlags(window_flags)

        from nativmix.utils.paths import get_icon_path

        icon_path = get_icon_path()
        if icon_path:
            self.setWindowIcon(QIcon(str(icon_path)))
        else:
            self.setWindowIcon(QIcon.fromTheme(get_desktop_file_name(), QIcon.fromTheme("audio-volume-high")))

        # UI Stabilization: Fix size to prevent jumping for tiling engines
        self.setMinimumSize(400, WINDOW_MIN_HEIGHT)
        self.resize(400, 420)

        # Flicker Protection: Disable updates until audit is finished
        self.setUpdatesEnabled(False)

        # ARGB surface is required for border-radius to clip corners correctly.
        # Wayland always supports ARGB; alpha=255 keeps the window opaque when
        # transparency is disabled, but the compositor still sees transparent corners.
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._setup_ui()

        # ── Universal Volume Sync ──
        # Delay startup sync slightly to allow background threads to connect.
        QTimer.singleShot(250, self.sync_ui_to_hardware)

    @property
    def mixer_facade(self) -> MixerFacade:
        """Return the currently displayed local or receiver mixer boundary."""
        return self._mixer

    def set_mixer_facade(self, mixer_facade: MixerFacade) -> None:
        """Atomically switch the mirrored area without changing laptop managers."""
        if mixer_facade is self._mixer:
            self._on_mixer_state_changed()
            return
        old = self._mixer
        if not old.is_remote and self._crossfader_persist_timer.isActive():
            self._crossfader_persist_timer.stop()
            self.persist_active_profile_channels()
        self._crossfader_midi_learning = False
        self._crossfader_learn_absorb_cc = False
        try:
            old.state_changed.disconnect(self._on_mixer_state_changed)
        except (AttributeError, RuntimeError, TypeError):
            pass
        old_volume_signal = getattr(old, "channel_volumes_changed", None)
        if old_volume_signal is not None:
            try:
                old_volume_signal.disconnect(self.on_remote_channel_volumes_changed)
            except (RuntimeError, TypeError):
                pass
        try:
            old.status_changed.disconnect(self._update_remote_banner)
        except (AttributeError, RuntimeError, TypeError):
            pass
        try:
            old.pending_changed.disconnect(self._on_mixer_pending_changed)
        except (AttributeError, RuntimeError, TypeError):
            pass
        self._mixer = mixer_facade
        self.settings_panel.set_mixer_facade(mixer_facade)
        self._update_midi_cc_banner(self.settings_panel.midi_cc_warning.text())
        self._volume_warning_overlay._expire()
        mixer_facade.state_changed.connect(self._on_mixer_state_changed)
        volume_signal = getattr(mixer_facade, "channel_volumes_changed", None)
        if volume_signal is not None:
            volume_signal.connect(self.on_remote_channel_volumes_changed)
        mixer_facade.status_changed.connect(self._update_remote_banner)
        mixer_facade.pending_changed.connect(self._on_mixer_pending_changed)
        self._on_mixer_pending_changed("profiles", False)
        self._on_mixer_pending_changed("channels", False)
        self._mixer_structure_signature: object | None = None
        self._on_mixer_state_changed()

    @pyqtSlot(list)
    @_slot_guard
    def on_remote_channel_volumes_changed(self, changes: list[tuple[int, float]]) -> None:
        """Update only affected faders for receiver volume-only deltas."""
        if not self._mixer.is_remote:
            return
        widgets = {widget.channel_index: widget for widget in self._channels}
        for channel_index, volume in changes:
            widget = widgets.get(channel_index)
            if widget is not None:
                widget.warn_if_unmapped()
                widget.set_volume(float(volume))

    def _update_midi_cc_banner(self, detail: str) -> None:
        self._midi_cc_banner.setText(
            "Warning: local MIDI CC bindings overlap. Open Settings for affected actions." if detail else ""
        )
        self._midi_cc_banner.setToolTip(detail)
        self._midi_cc_banner.setVisible(bool(detail) and not self._mixer.is_remote)

    @pyqtSlot(str, bool)
    def _on_mixer_pending_changed(self, control_key: str, pending: bool) -> None:
        editable = not self._mixer.is_remote or (self._mixer.editing_allowed and not self._remote_view_unavailable())
        if control_key == "profiles":
            for control in (self._profile_combo, self._profile_add_btn, self._profile_delete_btn):
                control.setEnabled(editable and not pending)
        elif control_key == "channels":
            self._add_midi_btn.setEnabled(editable and not pending)
            self._bulk_delete_btn.setEnabled(editable and not pending)

    @pyqtSlot()
    def _on_mixer_state_changed(self) -> None:
        """Render one committed facade state on the Qt main thread."""
        channels = self._mixer.all_channels()
        signature = (
            self._mixer.active_profile_id,
            tuple((channel.get("channel_id"), channel["index"], channel.get("is_midi")) for channel in channels),
            tuple(self._mixer.get_channel_order()),
        )
        if signature != getattr(self, "_mixer_structure_signature", None):
            self._mixer_structure_signature = signature
            self._rebuild_channels()
        else:
            for channel in self._channels:
                channel.refresh()
        for channel in self._channels:
            channel.set_volume(self._mixer.get_channel_volume(channel.channel_index))
            channel.set_mute_state(self._mixer.is_channel_muted(channel.channel_index))
            channel.set_gain_control_supported(self._mixer.gain_control_supported)
            channel.set_v_sink_supported(
                self._mixer.v_sink_supported,
                self._mixer.v_sink_capability_reason,
            )
        self._populate_profile_combo()
        editable = not self._mixer.is_remote or (self._mixer.editing_allowed and not self._remote_view_unavailable())
        for control in (self._profile_combo, self._profile_add_btn, self._profile_delete_btn):
            control.setEnabled(editable and not self._mixer.is_pending("profiles"))
        self._add_midi_btn.setEnabled(editable and not self._mixer.is_pending("channels"))
        self._bulk_delete_btn.setEnabled(editable and not self._mixer.is_pending("channels"))
        for channel in self._channels:
            channel.set_remote_editable(editable)
        if self._mixer.active_profile_id:
            try:
                profile = self._mixer.load_profile(self._mixer.active_profile_id)
                self.settings_panel.update_profile_ui(profile, len(self._mixer.list_profiles()) > 1)
            except (KeyError, RuntimeError, ValueError):
                logger.debug("Active mixer profile disappeared during refresh", exc_info=True)
        self._update_remote_banner()
        self.refresh_layout()
        self.refresh_crossfader_ui()

    def _update_remote_banner(self, *_args: object) -> None:
        if hasattr(self, "_profile_scope_label"):
            scope = "Remote profile" if self._mixer.is_remote else "Local profile"
            if self._mixer.is_remote and self._mixer.receiver_name:
                scope = f"{scope} · {self._mixer.receiver_name}"
            self._profile_scope_label.setText(scope)
            self._profile_combo.setAccessibleName(scope)
            self._profile_add_btn.setAccessibleName(f"{scope} actions")
        if not self._mixer.is_remote:
            self._remote_banner.setVisible(False)
            return
        status = self._mixer.sync_status
        peer = self._mixer.receiver_name or "receiver"
        text = f"Remote mixer — {peer}"
        self._remote_banner.setText(text)
        self._remote_banner.setAccessibleName(f"Remote mixer for {peer}")
        self._remote_banner.setToolTip(
            f"{self._mixer.active_profile_name or 'No profile'} · {status}\n{self._mixer.sync_detail}"
        )
        self._remote_banner.setVisible(True)
        if hasattr(self, "_empty_state"):
            self._update_empty_state()
            self._on_mixer_pending_changed("profiles", self._mixer.is_pending("profiles"))
            self._on_mixer_pending_changed("channels", self._mixer.is_pending("channels"))

    def _setup_ui(self) -> None:
        # ── Central widget ─────────────────────────────────────────────
        central = QFrame()
        central.setObjectName("MainFrame")
        self.setCentralWidget(central)

        self._apply_transparency()
        self._root_layout = QVBoxLayout(central)
        self._root_layout.setContentsMargins(*ROOT_MARGINS)
        self._root_layout.setSpacing(ROOT_SPACING)
        root = self._root_layout

        self._remote_banner = _ElidedLabel()
        self._remote_banner.setObjectName("remote_mixer_banner")
        self._remote_banner.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        banner_font = self._remote_banner.font()
        banner_font.setBold(True)
        banner_font.setPointSize(max(8, banner_font.pointSize() - 1))
        self._remote_banner.setFont(banner_font)
        self._remote_banner.setMargin(1)
        self._remote_banner.setWordWrap(False)
        self._remote_banner.setMaximumWidth(240)
        self._remote_banner.setVisible(False)

        # ── Collapsible Settings Area & Pin ────────────────────────────
        top_bar = _ResponsiveFlow(spacing=8, justify=False)

        self._toggle_settings_btn = QToolButton()
        self._toggle_settings_btn.setText("Settings")
        self._toggle_settings_btn.setCheckable(True)
        self._toggle_settings_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._toggle_settings_btn.setArrowType(Qt.ArrowType.RightArrow)
        self._toggle_settings_btn.setToolTip("Show or hide the settings sidebar.")
        self._toggle_settings_btn.setChecked(False)
        self._toggle_settings_btn.toggled.connect(self._on_settings_toggled)

        settings_row = QHBoxLayout()
        settings_row.setContentsMargins(0, 0, 0, 0)
        settings_row.addWidget(self._toggle_settings_btn, alignment=Qt.AlignmentFlag.AlignLeft)
        top_bar.add_layout(settings_row, self._toggle_settings_btn.sizeHint().width())

        # ── Profile selector ────────────────────────────────────────────
        profile_row = None
        if self._profile_manager is not None:
            self._profile_combo = QComboBox()
            self._profile_combo.setEditable(True)
            self._profile_combo.setMinimumWidth(120)
            self._profile_combo.setToolTip("Active profile — click to switch, type to rename")
            self._populate_profile_combo()

            self._profile_add_btn = QToolButton()
            self._profile_add_btn.setText("Profile")
            self._profile_add_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            self._profile_add_btn.setAccessibleName("Profile actions")
            self._profile_add_btn.setToolTip("Create, duplicate, rename, save or delete a profile.")
            profile_add_menu = QMenu(self._profile_add_btn)
            _menu_action(profile_add_menu, "Create blank profile").triggered.connect(self._on_add_profile_clicked)
            _menu_action(profile_add_menu, "Duplicate current profile").triggered.connect(
                self._on_duplicate_profile_clicked
            )
            _menu_action(profile_add_menu, "Rename current profile…").triggered.connect(
                lambda checked=False: self._focus_profile_name_editor()
            )
            _menu_action(profile_add_menu, "Save current profile").triggered.connect(
                lambda checked=False: self.settings_panel.save_profile_requested.emit()
            )
            profile_add_menu.addSeparator()
            self._profile_delete_btn = _menu_action(profile_add_menu, "Delete current profile…")
            self._profile_delete_btn.triggered.connect(self._on_delete_profile_clicked)
            profile_add_menu.aboutToShow.connect(
                lambda: self._profile_delete_btn.setEnabled(
                    len(self._mixer.list_profiles()) > 1
                    and not self._mixer.is_pending("profiles")
                    and (not self._mixer.is_remote or self._mixer.editing_allowed)
                )
            )
            self._profile_add_btn.setMenu(profile_add_menu)

            profile_row = QHBoxLayout()
            profile_row.setContentsMargins(0, 0, 0, 0)
            profile_row.setSpacing(4)
            self._profile_scope_label = _ElidedLabel("Local profile")
            self._profile_scope_label.setTextFormat(Qt.TextFormat.PlainText)
            self._profile_scope_label.setMinimumWidth(
                self._profile_scope_label.fontMetrics().horizontalAdvance("Remote profile")
            )
            self._profile_scope_label.setMaximumWidth(240)
            self._profile_scope_label.setBuddy(self._profile_combo)
            profile_row.addWidget(self._profile_scope_label)
            profile_row.addWidget(self._profile_combo)
            profile_row.addWidget(self._profile_add_btn)
            self._profile_combo.setAccessibleName("Local profile")

            # Debounce rename: only save after 500 ms of no typing
            self._profile_rename_timer = QTimer(self)
            self._profile_rename_timer.setSingleShot(True)
            self._profile_rename_timer.setInterval(500)
            self._profile_rename_timer.timeout.connect(self._apply_profile_rename)

            self._profile_combo.currentIndexChanged.connect(self._on_profile_selected)
            self._profile_combo.editTextChanged.connect(lambda _: self._profile_rename_timer.start())

            self._profile_manager.profile_list_changed.connect(self._populate_profile_combo)
            self._profile_manager.profile_changed.connect(self._on_profile_changed_externally)

        self._target_local_btn = QToolButton()
        self._target_local_btn.setText("Local")
        self._target_remote_btn = QToolButton()
        self._target_remote_btn.setText("Remote")
        self._target_group = QButtonGroup(self)
        self._target_group.setExclusive(True)
        for target_button, target in ((self._target_local_btn, "local"), (self._target_remote_btn, "remote")):
            target_button.setCheckable(True)
            target_button.setAutoRaise(False)
            target_button.setProperty("mixerTarget", target)
            target_button.setAccessibleName(f"Show {target} mixer")
            self._target_group.addButton(target_button)
        self._target_local_btn.setToolTip("Show and control this computer's mixer.")
        self._target_remote_btn.setToolTip(
            "Show and control the connected remote computer's mixer with the GUI and local MIDI hardware."
        )
        self._target_local_btn.setChecked(True)
        self._target_group.buttonClicked.connect(self._on_target_button_clicked)
        target_row = QHBoxLayout()
        target_row.setContentsMargins(0, 0, 0, 0)
        target_row.setSpacing(0)
        target_row.addWidget(self._target_local_btn)
        target_row.addWidget(self._target_remote_btn)
        self._target_switch = QWidget()
        self._target_switch.setLayout(target_row)
        self._target_switch.setAccessibleName("Mixer target")
        self._target_switch.setVisible(False)
        target_profile_row = QHBoxLayout()
        target_profile_row.setContentsMargins(0, 0, 0, 0)
        target_profile_row.setSpacing(8)
        target_profile_row.addWidget(self._target_switch)
        if profile_row is not None:
            target_profile_row.addLayout(profile_row)
        self._target_profile_controls = top_bar.add_layout(target_profile_row, 350)
        mixer_controls = QHBoxLayout()
        mixer_controls.setContentsMargins(0, 0, 0, 0)
        mixer_controls.setSpacing(6)
        self._channel_actions = QWidget()
        self._channel_actions_layout = QHBoxLayout(self._channel_actions)
        self._channel_actions_layout.setContentsMargins(0, 0, 0, 0)
        self._channel_actions_layout.setSpacing(4)
        mixer_controls.addWidget(self._channel_actions)
        self._mixer_controls = top_bar.add_layout(mixer_controls, 400)
        top_bar.add_widget(self._remote_banner, 180, align_right=True)
        root.addWidget(top_bar)

        self.settings_panel = SettingsPanel(
            self._config,
            profile_manager=self._profile_manager,
            mixer_facade=self._mixer,
            profile_actions_in_toolbar=True,
            gui_settings=self.settings,
        )
        self._compact_btn = self.settings_panel._compact_cb
        self._compact_btn.toggled.connect(self._on_compact_toggled)
        self.settings_panel.mixer_colors_changed.connect(self._apply_mixer_color_visibility)
        self.settings_panel.mixer_rows_changed.connect(self._on_mixer_rows_changed)
        self.settings_panel.mixer_strips_per_row_changed.connect(self._on_mixer_strips_per_row_changed)
        self.settings_panel.mixer_view_changed.connect(self._on_mixer_view_changed)
        self.settings_panel.window_decorations_changed.connect(self._on_window_decorations_changed)
        self.settings_panel.prevent_moving_changed.connect(self._on_prevent_moving_changed)
        self.settings_panel.prevent_resizing_changed.connect(self._on_prevent_resizing_changed)
        self.settings_panel.set_prevent_moving_supported(
            not self._show_window_decorations or is_windows()
        )
        self._pin_btn = self.settings_panel._stay_open_cb
        self._pin_btn.toggled.connect(self._on_pin_toggled)
        self._midi_cc_banner = QLabel()
        self._midi_cc_banner.setWordWrap(True)
        self._midi_cc_banner.setStyleSheet("font-weight: bold;")
        root.addWidget(self._midi_cc_banner)
        self.settings_panel.midi_cc_conflicts_changed.connect(self._update_midi_cc_banner)
        self._update_midi_cc_banner(self.settings_panel.midi_cc_warning.text())
        self._update_checker = UpdateChecker(self._config, parent=self)
        self.settings_panel.update_checks_changed.connect(self._on_update_checks_changed)
        self.settings_panel.mixer_target_changed.connect(self._sync_target_switch)
        self.settings_panel.remote_mixer_availability_changed.connect(self._on_remote_mixer_availability_changed)
        self.settings_panel.remote_mixer_enabled_changed.connect(self._on_remote_mixer_enabled_changed)
        self.settings_panel.remote_mixer_status_changed.connect(self._on_remote_mixer_status_changed)
        self._sync_target_switch(self.settings_panel.mixer_target)
        self._on_remote_mixer_enabled_changed(self._config.remote_midi_send_enabled)
        self._update_checker.release_available.connect(self._on_update_available)

        # ── Scrollable channel area ────────────────────────────────────
        self._empty_state = QLabel("No channels in this profile.\nAdd a channel or open Settings for USB setup.")
        self._empty_state.setTextFormat(Qt.TextFormat.PlainText)
        self._empty_state.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_state.setWordWrap(True)
        self._empty_state.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._empty_state.hide()
        self._channel_scroll = QScrollArea()
        self._channel_scroll.setWidgetResizable(True)
        self._channel_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._channel_scroll.viewport().setAutoFillBackground(False)
        self._channel_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._channel_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        self._channel_container = QWidget()
        self._ch_layout = QGridLayout(self._channel_container)
        self._ch_layout.setContentsMargins(0, 0, 0, 0)
        self._ch_layout.setSpacing(1)
        self._ch_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self._channel_row_separators: list[QFrame] = []
        self._channel_grid_rows = 0
        self._channel_grid_columns = 0
        self._channel_row_counts: list[int] = []

        self._channel_scroll.setWidget(self._channel_container)
        self._drag_channel_index: int | None = None
        self._drag_global_pos: QPoint | None = None
        self._drag_autoscroll_timer = QTimer(self)
        self._drag_autoscroll_timer.setInterval(35)
        self._drag_autoscroll_timer.timeout.connect(self._autoscroll_channel_drag)
        self._drag_press_offset = QPoint()
        self._drag_preview: QLabel | None = None
        self._drag_source_widget: ChannelWidget | None = None
        self._channel_slot_rects: dict[int, QRect] = {}

        # ── Add Channel Button ──
        self._add_midi_btn = QPushButton("+ Add Channel")
        self._add_midi_btn.setToolTip("Add a MIDI-controlled channel.")
        self._add_midi_btn.clicked.connect(self._on_add_midi_clicked)
        _compact = self._config.compact_mode
        self._add_midi_btn.setVisible(not _compact)

        # ── Edit Channels Toggle Button ──
        self._edit_midi_btn = QPushButton("✏ Edit Channels")
        self._edit_midi_btn.setToolTip("Show channel assignments, options and MIDI bindings.")
        self._edit_midi_btn.setCheckable(True)
        self._edit_midi_btn.setVisible(not _compact)
        self._edit_midi_btn.toggled.connect(self._on_edit_midi_toggled)
        self._sync_local_add_channel_state()

        # ── Bulk-action buttons (shown when strips are selected) ────────
        self._bulk_delete_btn = QPushButton("Delete Selected")
        self._bulk_delete_btn.setVisible(False)
        self._bulk_delete_btn.setToolTip("Delete all selected MIDI channels")
        self._bulk_delete_btn.clicked.connect(self._on_bulk_delete)

        self._bulk_learn_btn = QPushButton("Learn Selected")
        self._bulk_learn_btn.setVisible(False)
        self._bulk_learn_btn.setToolTip("Start MIDI CC learn on all selected MIDI channels")
        self._bulk_learn_btn.clicked.connect(self._on_bulk_midi_learn)

        for button in (self._add_midi_btn, self._edit_midi_btn, self._bulk_delete_btn, self._bulk_learn_btn):
            button.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
            self._channel_actions_layout.addWidget(button)

        # ── Side column: settings and connection status ────────────────
        self._side_panel = QWidget()
        self._side_panel.setObjectName("mixer_side_panel")
        self._side_layout = QVBoxLayout(self._side_panel)
        self._side_layout.setContentsMargins(0, 0, 0, 0)
        self._side_layout.setSpacing(4)
        self._side_layout.addWidget(self.settings_panel, 1)
        self._mixer_area = QWidget()
        mixer_layout = QVBoxLayout(self._mixer_area)
        mixer_layout.setContentsMargins(0, 0, 0, 0)
        mixer_layout.addWidget(self._empty_state, 1)
        mixer_layout.addWidget(self._channel_scroll, 1)
        self._workspace_splitter = QSplitter(Qt.Orientation.Horizontal)
        self._workspace_splitter.setAccessibleName("Settings sidebar size")
        self._workspace_splitter.setChildrenCollapsible(False)
        self._workspace_splitter.addWidget(self._side_panel)
        self._workspace_splitter.addWidget(self._mixer_area)
        self._workspace_splitter.setStretchFactor(0, 0)
        self._workspace_splitter.setStretchFactor(1, 1)
        self._sidebar_width = max(
            self.settings_panel.side_rail_width_hint(),
            self.settings.value("sidebar/width", 240, type=int),
        )
        self._sidebar_height = max(100, self.settings.value("sidebar/height", 240, type=int))
        self._workspace_splitter.splitterMoved.connect(self._on_sidebar_resized)
        root.addWidget(self._workspace_splitter, 1)
        self._crossfader_bar = CrossfaderBar(self)
        self._crossfader_bar.position_changed.connect(self._on_crossfader_position_changed)
        self._crossfader_bar.midi_learn_requested.connect(self._on_crossfader_learn_requested)
        self._crossfader_bar.midi_clear_requested.connect(self._on_crossfader_clear_requested)
        self._crossfader_bar.side_assignment_toggled.connect(self._on_crossfader_side_assignment_toggled)
        root.addWidget(self._crossfader_bar)
        self.settings_panel.crossfader_enabled_changed.connect(self._on_crossfader_enabled_changed)
        self._side_panel_narrow: bool | None = None
        self._update_side_panel_orientation()

        # ── Size Grip (for frameless resizing) ─────────────────────────
        self._size_grip = QSizeGrip(central)
        self._size_grip.setFixedSize(self._size_grip.sizeHint())
        self._place_size_grip()
        self.settings_panel.set_prevent_resizing_supported(not self._config.compact_mode)

        # ── Build initial channels ─────────────────────────────────────
        self._rebuild_channels()
        self.refresh_layout()
        self.refresh_crossfader_ui()

        # ── Restore geometry ───────────────────────────────────────────
        geom = self.settings.value("geometry")
        self._has_saved_geometry = bool(geom)
        # Debounce geometry writes: moveEvent/resizeEvent fire on every pixel.
        # The timer is restarted on each call; the actual write happens once,
        # 500 ms after the last movement/resize ends.
        self._geometry_save_timer = QTimer(self)
        self._geometry_save_timer.setSingleShot(True)
        self._geometry_save_timer.setInterval(500)
        self._geometry_save_timer.timeout.connect(self._flush_geometry)
        if geom:
            self.restoreGeometry(geom)
            # Guard: if the restored position is off every screen (e.g. after a
            # resolution change or panel resize) move the window to the primary
            # screen's available area so it stays visible.
            win_rect = self.frameGeometry()
            on_screen = any(s.availableGeometry().intersects(win_rect) for s in QApplication.screens())
            if not on_screen:
                logger.debug("Restored geometry is off-screen – resetting to primary screen")
                self.settings.remove("geometry")
                primary = QApplication.primaryScreen()
                if primary:
                    ag = primary.availableGeometry()
                    self.move(ag.x(), ag.y())

        if self._initial_prevent_resizing and not self._config.compact_mode:
            self._set_prevent_resizing(True)

        # ── Restore GUI state ──────────────────────────────────────────
        self._toggle_settings_btn.setChecked(self.settings.value("sidebar/visible", True, type=bool))
        self._on_settings_toggled(self._toggle_settings_btn.isChecked())
        if self.settings.value('edit_midi_active', False, type=bool):
            self._edit_midi_btn.setChecked(True)

        # ── Signal connections ─────────────────────────────────────────
        self._config.mapping_changed.connect(self._on_mapping_changed)
        self._config.routing_pause_changed.connect(self._on_routing_pause_changed)
        self._config.settings_changed.connect(self._apply_transparency)
        self._config.settings_changed.connect(self._on_settings_updated)
        self._backend.other_apps_changed.connect(self._on_other_apps_changed)
        if hasattr(self._backend, "unresolved_targets_changed"):
            self._backend.unresolved_targets_changed.connect(self._on_unresolved_targets_changed)
        if hasattr(self._backend, "target_inventory_changed"):
            self._backend.target_inventory_changed.connect(self._on_target_inventory_changed)
        if hasattr(self._backend, "status_changed"):
            # Use QueuedConnection to guarantee GUI-thread delivery: status_changed
            # may be emitted from a background thread (e.g. _PipeWirePollerThread in
            # PW-only / Flatpak mode), and direct cross-thread calls to UI methods
            # are unsafe and can cause the window to remain hidden on startup.
            self._backend.status_changed.connect(
                self._on_audio_status_changed,
                Qt.ConnectionType.QueuedConnection,
            )
        if hasattr(self._backend, "capability_changed"):
            self._backend.capability_changed.connect(
                self._on_capability_changed,
                Qt.ConnectionType.QueuedConnection,
            )
        if hasattr(self._backend, "routing_owner_status_changed"):
            self._backend.routing_owner_status_changed.connect(
                self.settings_panel.set_routing_owner_status,
                Qt.ConnectionType.QueuedConnection,
            )

        # Qt emits paletteChanged when the system theme switches – no CSS needed
        QApplication.instance().paletteChanged.connect(self._on_palette_changed)

        self.settings_panel.panic_triggered.connect(self._on_panic_triggered)
        self.settings_panel.master_refresh_requested.connect(self._on_master_refresh)
        self.settings_panel.master_output_changed.connect(self._on_master_changed)
        if self._midi:
            self.settings_panel.midi_panic_triggered.connect(self._midi.restart_midi)
        # ── Initial Population ──
        self._on_master_refresh()

    @pyqtSlot(bool)
    @_slot_guard
    def _on_update_checks_changed(self, enabled: bool) -> None:
        if enabled:
            self._update_checker.check_now()
        else:
            self._update_checker.cancel()

    def check_for_updates_at_startup(self) -> None:
        """Start the opted-in check after startup coordination has completed."""
        self._update_checker.check_at_startup()

    @pyqtSlot(str, str)
    @_slot_guard
    def _on_update_available(self, installed_version: str, available_version: str) -> None:
        dialog = QMessageBox(self)
        dialog.setWindowTitle("NativMix update available")
        dialog.setText(f"NativMix {available_version} is available.")
        dialog.setInformativeText(
            f"Installed version: {installed_version}\n"
            f"Available version: {available_version}\n\n"
            "NativMix will only open the release page; it will not download or run anything."
        )
        view_release = dialog.addButton("View release", QMessageBox.ButtonRole.ActionRole)
        ignore_release = dialog.addButton("Ignore this version", QMessageBox.ButtonRole.DestructiveRole)
        dialog.addButton("Remind me later", QMessageBox.ButtonRole.RejectRole)
        dialog.exec()

        clicked = dialog.clickedButton()
        if clicked is view_release:
            QDesktopServices.openUrl(QUrl(RELEASE_PAGE_URL))
        elif clicked is ignore_release:
            self._update_checker.ignore_version(available_version)

    # ------------------------------------------------------------------
    # Channel management
    # ------------------------------------------------------------------

    def _rebuild_channels(self) -> None:
        # Layout Batching: Disable layout updates during population
        self._end_channel_drag_visuals()
        self._drag_autoscroll_timer.stop()
        self._drag_channel_index = None
        self._drag_global_pos = None
        self._channel_slot_rects = {}
        self._ch_layout.setEnabled(False)
        try:
            while self._ch_layout.count():
                item = self._ch_layout.takeAt(0)
                widget = item.widget()
                if widget:
                    widget.deleteLater()
            self._channel_row_separators.clear()
            self._channels.clear()
            # Channel indices change on rebuild; old selection is no longer valid.
            self._selected_channels.clear()
            self._last_clicked_index = -1

            widgets_by_id: dict[int, ChannelWidget] = {}
            for ch_dict in self._mixer.all_channels():
                i = ch_dict["index"]
                is_midi = ch_dict.get("is_midi", False)
                # In USB mode MIDI widgets are purged by refresh_layout anyway;
                # skip creating them to avoid the wasted create-then-destroy cycle.
                if is_midi and self._mixer.input_mode == "usb":
                    continue
                w = ChannelWidget(i, self._mixer, self._mixer, is_midi=is_midi)
                w.set_show_mixer_colors(self.settings.value("mixer/show_colors", True, type=bool))
                w.set_knob_view(self.settings.value("mixer/view", "fader", type=str) == "knob")
                widgets_by_id[i] = w
                # Apply current edit mode so buttons show/hide correctly —
                # kept outside the self._midi guard so it fires on every rebuild.
                if w.is_midi_channel and hasattr(self, "_edit_midi_btn") and not self._mixer.is_remote:
                    w.set_edit_mode(self._edit_midi_btn.isChecked())
                if hasattr(self, "_edit_midi_btn"):
                    w.set_setup_controls_visible(self._channel_setup_controls_visible())
                    if self._mixer.is_remote:
                        w.set_edit_mode(self._channel_setup_controls_visible())

                # Apply compact mode
                if hasattr(self, "_compact_btn"):
                    w.set_compact_mode(self._compact_btn.isChecked())

                # Wire multi-select: Ctrl/Shift-click on the channel label
                w.strip_clicked.connect(self._on_strip_clicked)
                w.audio_target_warning.connect(self._show_volume_warning)
                w.minimum_height_changed.connect(self._update_channel_row_minimums)
                w._sep.drag_started.connect(self._on_channel_drag_started)
                w._sep.drag_moved.connect(self._on_channel_drag_moved)
                w._sep.drag_finished.connect(self._on_channel_drag_finished)
                w._sep.move_requested.connect(self._move_channel_by_step)
                if is_windows() and not self._mixer.is_remote:
                    w.mute_hotkey_learn_requested.connect(self._on_mute_hotkey_learn_requested)
                    w.mute_hotkey_changed.connect(self._rebuild_mute_hotkeys)

                # Apply the effective gain capability so newly created widgets
                # reflect the probe result even if the signal fired before rebuild.
                if hasattr(self._mixer, "gain_control_supported"):
                    w.set_gain_control_supported(self._mixer.gain_control_supported)
                backend_v_sink_supported = getattr(self._mixer, "v_sink_supported", None)
                if isinstance(backend_v_sink_supported, bool):
                    w.set_v_sink_supported(
                        backend_v_sink_supported,
                        getattr(self._mixer, "v_sink_capability_reason", ""),
                    )

            order = list(widgets_by_id)
            if self._mixer is not None:
                order = self._mixer.get_channel_order()
            # A strip missing from the stored order must still be parented by
            # the layout; otherwise showing it creates a stray top-level window.
            order = [channel_id for channel_id in order if channel_id in widgets_by_id]
            order.extend(channel_id for channel_id in sorted(widgets_by_id) if channel_id not in order)
            self._channels = [widgets_by_id[channel_id] for channel_id in sorted(widgets_by_id)]
            if hasattr(self, "_edit_midi_btn"):
                # Remote visibility depends on the full channel set, unknown until every strip exists.
                self._sync_channel_setup_controls()

            self._apply_visual_channel_order(order)
        finally:
            self._ch_layout.setEnabled(True)
            self._ch_layout.update()
            # Hide bulk buttons since the selection was cleared.
            if hasattr(self, '_bulk_delete_btn'):
                self._update_selection_ui()
        if is_windows() and not self._mixer.is_remote:
            self._rebuild_mute_hotkeys()

    def set_mute_hotkey_manager(self, manager) -> None:
        """Attach the Windows hotkey manager created by the composition root."""
        self._mute_hotkeys = manager
        self._rebuild_mute_hotkeys()

    def _rebuild_mute_hotkeys(self) -> None:
        manager = self._mute_hotkeys
        if manager is None:
            return
        manager.rebuild(self._config.get_all_mute_hotkeys())
        for widget in self._channels:
            widget._refresh_mute_tooltip()

    @_slot_guard
    def _on_mute_hotkey_learn_requested(self, channel: int) -> None:
        if self._mute_hotkeys is None:
            return
        for widget in self._channels:
            widget.set_mute_hotkey_learning(widget.channel_index == channel)
        self._mute_hotkeys.start_learn(channel)

    @_slot_guard
    def _on_mute_hotkey_learned(self, channel: int, hotkey: str) -> None:
        self._config.set_mute_hotkey(channel, hotkey)
        for widget in self._channels:
            widget.set_mute_hotkey_learning(False)
        self._rebuild_mute_hotkeys()

    @_slot_guard
    def _on_mute_hotkey_learn_cancelled(self, channel: int) -> None:
        for widget in self._channels:
            widget.set_mute_hotkey_learning(False)

    def _visual_channel_order(self) -> list[int]:
        order: list[int] = []
        for position in range(self._ch_layout.count()):
            widget = self._ch_layout.itemAt(position).widget()
            if isinstance(widget, ChannelWidget):
                order.append(widget.channel_index)
        return order

    def _reorder_animation_duration(self) -> int:
        style = self.style()
        if style is None:
            return 0
        duration = style.styleHint(QStyle.StyleHint.SH_Widget_Animation_Duration, None, self)
        # Respect a disabled desktop animation setting; otherwise keep reorder motion brisk.
        return 0 if duration <= 0 else min(duration, 180)

    def _apply_visual_channel_order(self, order: list[int], animate: bool = False) -> None:
        widgets = {widget.channel_index: widget for widget in self._channels}
        old_positions = {channel_id: widget.pos() for channel_id, widget in widgets.items()}
        for channel_widget in widgets.values():
            if channel_widget._reorder_animation is not None:
                channel_widget._reorder_animation.stop()
        while self._ch_layout.count():
            self._ch_layout.takeAt(0)
        for separator in self._channel_row_separators:
            separator.deleteLater()
        self._channel_row_separators.clear()
        for row in range(self._channel_grid_rows * 2):
            self._ch_layout.setRowStretch(row, 0)
            self._ch_layout.setRowMinimumHeight(row, 0)
        self._ch_layout.setColumnStretch(self._channel_grid_columns, 0)
        rows = min(self.settings_panel._mixer_rows.value(), max(1, len(order)))
        strips_per_row = self.settings_panel._mixer_strips_per_row.value()
        if strips_per_row > 0:
            required_rows = max(1, (len(order) + strips_per_row - 1) // strips_per_row)
            if required_rows > self.settings_panel._mixer_rows.value():
                with QSignalBlocker(self.settings_panel._mixer_rows):
                    self.settings_panel._mixer_rows.setValue(required_rows)
                self.settings.setValue("mixer/rows", self.settings_panel._mixer_rows.value())
            rows = max(rows, required_rows)
        rows = min(rows, max(1, len(order)))
        self._channel_grid_rows = rows
        if strips_per_row > 0 and rows == required_rows:
            self._channel_row_counts = [
                min(strips_per_row, max(0, len(order) - row * strips_per_row))
                for row in range(rows)
            ]
        else:
            self._channel_row_counts = [
                len(order) // rows + (1 if row < len(order) % rows else 0)
                for row in range(rows)
            ]
        columns = max(1, max(self._channel_row_counts))
        self._channel_grid_columns = columns
        position = 0
        for row, count in enumerate(self._channel_row_counts):
            for column in range(count):
                widget = widgets.get(order[position])
                if widget is not None:
                    self._ch_layout.addWidget(widget, row * 2, column)
                position += 1
        for row in range(rows):
            self._ch_layout.setRowStretch(row * 2, 1)
            if row:
                separator = QFrame(self._channel_container)
                separator.setFrameShape(QFrame.Shape.HLine)
                separator.setFrameShadow(QFrame.Shadow.Sunken)
                self._ch_layout.addWidget(separator, row * 2 - 1, 0, 1, columns)
                self._channel_row_separators.append(separator)
        self._ch_layout.setColumnStretch(columns, 1)
        self._update_channel_row_minimums()
        self._ch_layout.invalidate()
        self._ch_layout.activate()
        self._channel_slot_rects = {channel_id: widget.geometry() for channel_id, widget in widgets.items()}
        duration = self._reorder_animation_duration() if animate else 0
        if duration <= 0:
            return
        for channel_id, widget in widgets.items():
            start, end = old_positions[channel_id], widget.pos()
            if start == end or not widget.isVisible():
                continue
            animation = widget._reorder_animation
            if animation is None:
                animation = QPropertyAnimation(widget, b"pos", widget)
                animation.setEasingCurve(QEasingCurve.Type.OutCubic)
                widget._reorder_animation = animation
            animation.setDuration(duration)
            animation.setStartValue(start)
            animation.setEndValue(end)
            widget.move(start)
            animation.start()

    def _update_channel_row_minimums(self) -> None:
        minimum = max((widget.minimumHeight() for widget in self._channels), default=0)
        for row in range(self._channel_grid_rows):
            self._ch_layout.setRowMinimumHeight(row * 2, minimum)

    @pyqtSlot(int)
    @_slot_guard
    def _on_mixer_strips_per_row_changed(self, strips_per_row: int) -> None:
        order = self._visual_channel_order()
        rows = max(1, (len(order) + strips_per_row - 1) // strips_per_row) if strips_per_row else 1
        with QSignalBlocker(self.settings_panel._mixer_rows):
            self.settings_panel._mixer_rows.setValue(rows)
        self.settings.setValue("mixer/rows", self.settings_panel._mixer_rows.value())
        self._apply_visual_channel_order(order)

    @pyqtSlot(int)
    @_slot_guard
    def _on_mixer_rows_changed(self, rows: int) -> None:
        order = self._visual_channel_order()
        strips_per_row = (len(order) + rows - 1) // rows
        with QSignalBlocker(self.settings_panel._mixer_strips_per_row):
            self.settings_panel._mixer_strips_per_row.setValue(strips_per_row)
        self.settings.setValue("mixer/strips_per_row", self.settings_panel._mixer_strips_per_row.value())
        self._apply_visual_channel_order(order)

    @pyqtSlot(str)
    @_slot_guard
    def _on_mixer_view_changed(self, view: str) -> None:
        knob_view = view == "knob"
        for channel in self._channels:
            channel.set_knob_view(knob_view)

    def _channel_slot_rect(self, widget: ChannelWidget) -> QRect:
        """Layout destination of a strip, ignoring any in-flight reorder animation."""
        animation = widget._reorder_animation
        if animation is not None and animation.state() == QAbstractAnimation.State.Running:
            return self._channel_slot_rects.get(widget.channel_index, widget.geometry())
        return widget.geometry()

    def _start_channel_drag_visuals(self, channel_index: int, press_global: QPoint | None) -> None:
        self._end_channel_drag_visuals()
        source = next((item for item in self._channels if item.channel_index == channel_index), None)
        if source is None:
            return
        container = self._channel_container
        if press_global is not None:
            press_pos = container.mapFromGlobal(press_global)
        else:
            press_pos = source.geometry().center()
        self._drag_press_offset = press_pos - source.pos()
        floating = QLabel(container)
        floating.setObjectName("channel_drag_preview")
        floating.setPixmap(source.grab())
        floating.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        floating.resize(source.size())
        shadow = QGraphicsDropShadowEffect(floating)
        shadow.setBlurRadius(18)
        shadow.setOffset(0, 4)
        shadow.setColor(QColor(0, 0, 0, 110))
        floating.setGraphicsEffect(shadow)
        floating.move(source.pos())
        floating.show()
        floating.raise_()
        self._drag_preview = floating
        placeholder = QGraphicsOpacityEffect(source)
        placeholder.setOpacity(0.25)
        source.setGraphicsEffect(placeholder)
        self._drag_source_widget = source

    def _update_channel_drag_preview(self, global_pos: QPoint) -> None:
        floating = self._drag_preview
        if floating is None:
            return
        container = self._channel_container
        position = container.mapFromGlobal(global_pos) - self._drag_press_offset
        x = position.x()
        x = max(0, min(x, container.width() - floating.width()))
        y = max(0, min(position.y(), container.height() - floating.height()))
        floating.move(x, y)
        floating.raise_()

    def _end_channel_drag_visuals(self) -> None:
        if self._drag_preview is not None:
            self._drag_preview.hide()
            self._drag_preview.deleteLater()
            self._drag_preview = None
        if self._drag_source_widget is not None:
            try:
                self._drag_source_widget.setGraphicsEffect(None)
            except RuntimeError:
                logger.debug("Channel drag source was deleted before drag cleanup")
            self._drag_source_widget = None

    @pyqtSlot(int, object)
    @_slot_guard
    def _on_channel_drag_started(self, channel_index: int, press_global: QPoint | None = None) -> None:
        self._drag_channel_index = channel_index
        self._drag_global_pos = None
        self._start_channel_drag_visuals(channel_index, press_global)
        self._drag_autoscroll_timer.start()

    @pyqtSlot(int, object)
    @_slot_guard
    def _on_channel_drag_moved(self, channel_index: int, global_pos: QPoint) -> None:
        if channel_index != self._drag_channel_index:
            return
        self._drag_global_pos = global_pos
        self._update_channel_drag_preview(global_pos)
        self._move_dragged_channel(global_pos)

    @pyqtSlot(int, object)
    @_slot_guard
    def _on_channel_drag_finished(self, channel_index: int, global_pos: QPoint) -> None:
        if channel_index != self._drag_channel_index:
            return
        self._move_dragged_channel(global_pos)
        self._drag_autoscroll_timer.stop()
        self._drag_channel_index = None
        self._drag_global_pos = None
        self._end_channel_drag_visuals()
        if self._mixer is not None:
            self._mixer.set_channel_order(self._visual_channel_order())
            if self._mixer.is_remote:
                self._apply_visual_channel_order(self._mixer.get_channel_order(), animate=True)

    def _move_dragged_channel(self, global_pos: QPoint) -> None:
        source = self._drag_channel_index
        if source is None:
            return
        order = self._visual_channel_order()
        if source not in order:
            return
        local_pos = self._channel_container.mapFromGlobal(global_pos)
        widgets_by_id = {widget.channel_index: widget for widget in self._channels}
        row = min(
            range(self._channel_grid_rows),
            key=lambda index: abs(
                local_pos.y() - self._channel_slot_rect(
                    widgets_by_id[order[sum(self._channel_row_counts[:index])]]
                ).center().y()
            ),
        )
        first = sum(self._channel_row_counts[:row])
        last = first + self._channel_row_counts[row]
        target_slot = last
        for slot in range(first, last):
            widget = widgets_by_id[order[slot]]
            if local_pos.x() < self._channel_slot_rect(widget).center().x():
                target_slot = slot
                break
        source_slot = order.index(source)
        order.pop(source_slot)
        if target_slot > source_slot:
            target_slot -= 1
        if target_slot == source_slot:
            return
        order.insert(max(0, min(target_slot, len(order))), source)
        self._apply_visual_channel_order(order, animate=True)

    def _autoscroll_channel_drag(self) -> None:
        if self._drag_global_pos is None:
            return
        viewport = self._channel_scroll.viewport()
        viewport_pos = viewport.mapFromGlobal(self._drag_global_pos)
        scroll_bar = self._channel_scroll.horizontalScrollBar()
        margin = 32
        if viewport_pos.x() < margin:
            scroll_bar.setValue(scroll_bar.value() - 18)
        elif viewport_pos.x() > viewport.width() - margin:
            scroll_bar.setValue(scroll_bar.value() + 18)
        vertical_bar = self._channel_scroll.verticalScrollBar()
        if viewport_pos.y() < margin:
            vertical_bar.setValue(vertical_bar.value() - 18)
        elif viewport_pos.y() > viewport.height() - margin:
            vertical_bar.setValue(vertical_bar.value() + 18)
        self._update_channel_drag_preview(self._drag_global_pos)
        self._move_dragged_channel(self._drag_global_pos)

    @pyqtSlot(int, int)
    @_slot_guard
    def _move_channel_by_step(self, channel_index: int, direction: int) -> None:
        order = self._visual_channel_order()
        if channel_index not in order:
            return
        old_slot = order.index(channel_index)
        new_slot = max(0, min(len(order) - 1, old_slot + direction))
        if new_slot == old_slot:
            return
        order.pop(old_slot)
        order.insert(new_slot, channel_index)
        self._apply_visual_channel_order(order, animate=True)
        if self._mixer is not None:
            self._mixer.set_channel_order(order)
            if self._mixer.is_remote:
                self._apply_visual_channel_order(self._mixer.get_channel_order(), animate=True)

    def finalize_ui(self) -> None:
        """Called once hardware/audio audit is complete to enable rendering."""
        if not self.updatesEnabled():
            logger.debug("MainWindow: Hardware audit complete. Enabling UI updates.")
            self.setUpdatesEnabled(True)
            self.update()

    def set_show_requested(self, value: bool) -> None:
        """Set the show-in-flight guard flag (used by tray and IPC show handlers)."""
        self._show_requested = value
        if value:
            # New show cycle: wait for real activation before auto-hide.
            self._armed_for_autohide = False

    def set_force_quit(self) -> None:
        """Mark the window for a real quit so closeEvent does not intercept it."""
        self._force_quit = True

    # ------------------------------------------------------------------
    # Slots
    # ------------------------------------------------------------------

    @pyqtSlot(list)
    @_slot_guard
    def on_volumes_changed(self, volumes: list[float]) -> None:
        if self._mixer.is_remote:
            return
        for i, vol in enumerate(volumes):
            if i < len(self._channels):
                if self._channels[i]._slider.value() != int(vol * 100):
                    self._channels[i].warn_if_unmapped()
                if not self._config.midi_fader_feedback:
                    self._config.set_channel_volume(i, vol)
                displayed_volume = (
                    self._config.get_channel_volume(i)
                    if self._config.midi_fader_feedback
                    else vol
                )
                self._channels[i].set_volume(displayed_volume)

    def sync_sliders_from_config(self) -> None:
        """Refresh on-screen fader positions from persisted profile/config volumes."""
        for i in range(self._mixer.num_channels):
            if i >= len(self._channels):
                break
            self._channels[i].set_volume(self._mixer.get_channel_volume(i))
        logger.debug("Slider positions synced from config/profile")
        self.fader_display_synced.emit()

    @pyqtSlot(int, float)
    @_slot_guard
    def on_channel_volume_changed(self, channel_index: int, volume: float) -> None:
        if self._mixer.is_remote:
            return
        self._config.set_channel_volume(channel_index, volume)
        if 0 <= channel_index < len(self._channels):
            self._channels[channel_index].set_volume(volume)

    @pyqtSlot(int, float)
    @_slot_guard
    def on_channel_volume_requested(self, channel_index: int, volume: float) -> None:
        """Display optimistic local intent without changing confirmed config state."""
        if self._mixer.is_remote:
            return
        if 0 <= channel_index < len(self._channels):
            self._channels[channel_index].warn_if_unmapped()
            self._channels[channel_index].set_volume(volume)

    @pyqtSlot(bool)
    @_slot_guard
    def on_midi_connection_changed(self, connected: bool) -> None:
        """Reset Learn mode for all channels if connection is lost."""
        if not connected:
            logger.debug("MainWindow: MIDI connection lost, resetting Learn state.")
            if self.settings_panel.active_media_button is not None:
                self.settings_panel.active_media_button.cancel_learn()
            for widget in self._channels:
                widget.cancel_learn()

    @pyqtSlot()
    @_slot_guard
    def _refresh_controller_warning_targets(self) -> None:
        targets = {}
        if self._config.input_mode != "midi_only" and self._config.hw_channel_count > 0:
            targets["usb"] = self._config.hardware_port or "USB controller"
        if self._config.input_mode != "usb" and self._config.midi_device not in ("", "VIRTUAL_PORT"):
            targets["midi"] = normalize_midi_device_name(self._config.midi_device)
        for source in self._controller_warning_targets.keys() | targets.keys():
            if self._controller_warning_targets.get(source) != targets.get(source):
                self._controller_availability.pop(source, None)
        changed = targets != self._controller_warning_targets
        self._controller_warning_targets = targets
        if changed:
            self._update_controller_warning()

    def _update_controller_warning(self) -> None:
        details = []
        for source, name in self._controller_warning_targets.items():
            if self._controller_availability.get(source) is not False:
                continue
            details.append(f"{name} — waiting for reconnection")
        if details:
            self._volume_warning_overlay.set_persistent_warning(
                "Controller unavailable", "\n".join(details), self.screen()
            )
        else:
            self._volume_warning_overlay.clear_persistent_warning()

    def _set_controller_available(self, source: str, available: bool) -> None:
        self._refresh_controller_warning_targets()
        if source not in self._controller_warning_targets:
            return
        previous = self._controller_availability.get(source)
        self._controller_availability[source] = available
        if not available and previous is not False:
            name = self._controller_warning_targets[source]
            logger.warning("Controller unavailable (%s): %s", source, name)
        if previous != available:
            self._update_controller_warning()

    @pyqtSlot(bool)
    @_slot_guard
    def on_usb_controller_connection_changed(self, connected: bool) -> None:
        self._set_controller_available("usb", connected)

    @pyqtSlot(int, str, str, str, list, str)
    @_slot_guard
    def on_midi_controller_state(
        self,
        generation: int,
        status: str,
        _message: str,
        configured_name: str,
        _available_names: list[str],
        connected_name: str,
    ) -> None:
        if (
            generation < self._controller_midi_generation
            or midi_device_key(configured_name) != midi_device_key(self._config.midi_device)
        ):
            return
        self._controller_midi_generation = generation
        if status == "stable" and connected_name:
            self._set_controller_available("midi", True)
        elif status in ("error_temporary", "error_critical", "disabled") and not connected_name:
            self._set_controller_available("midi", False)

    @pyqtSlot(int, int, int)
    @_slot_guard
    def on_midi_cc_received(self, midi_channel: int, control_number: int, value: int) -> None:
        """
        Central Learn handshake for both volume-CC and mute-CC.
        Iterates all channels and acts on the first one that is in learn mode.
        A single break ensures one CC event never assigns to multiple channels.
        Mute-CC learn only captures on value==127 (button press) so fader
        movements cannot accidentally complete the learn.
        """
        if not self._mixer.is_remote and self._crossfader_midi_learning:
            self._config.set_crossfader_midi_binding(control_number, midi_channel=midi_channel)
            self._crossfader_midi_learning = False
            self._crossfader_learn_absorb_cc = True
            self._crossfader_bar.set_learning(False)
            self._crossfader_bar.set_midi_label(control_number, midi_channel)
            self.persist_active_profile_channels()
            return
        active_media = self.settings_panel.active_media_button
        if active_media is not None and active_media.isChecked():
            active_media.learn(midi_channel, control_number, value)
            return
        for widget in self._channels:
            if not widget.isVisible():
                continue
            if widget._media_learn_btn is not None and widget._media_learn_btn.isChecked():
                widget._media_learn_btn.learn(midi_channel, control_number, value)
                return
            if widget.is_waiting_for_volume_learn():
                self._mixer.set_midi_cc(
                    widget.channel_index,
                    control_number,
                    midi_channel=midi_channel,
                )
                widget.update_midi_cc(control_number, midi_channel)
                logger.debug(
                    "Volume Learn: M%d/CC%d → channel %d",
                    midi_channel + 1,
                    control_number,
                    widget.channel_index,
                )
                return
            if widget.is_waiting_for_mute_learn():
                if value != 127:
                    return
                self._mixer.set_midi_mute_cc(
                    widget.channel_index,
                    control_number,
                    midi_channel=midi_channel,
                )
                widget.update_midi_mute_cc(control_number, midi_channel)
                logger.debug(
                    "Mute-CC Learn: M%d/CC%d → channel %d",
                    midi_channel + 1,
                    control_number,
                    widget.channel_index,
                )
                return
        self._warn_on_unassigned_midi(midi_channel, control_number)

    def _warn_on_unassigned_midi(self, midi_channel: int, cc: int) -> None:
        if self.settings_panel.profile_cc_learning:
            return
        key = (midi_channel, cc)
        if self._mixer.is_remote:
            for widget in self._channels:
                index = widget.channel_index
                if key == (self._mixer.get_midi_channel(index), self._mixer.get_midi_cc(index)):
                    widget.warn_if_unmapped()
            # Snapshots omit machine-global actions, so an absent channel
            # binding alone cannot establish that the receiver ignores this CC.
            return
        mapped_channel = self._config.get_all_midi_mappings().get(key)
        if mapped_channel is not None:
            if 0 <= mapped_channel < len(self._channels):
                self._channels[mapped_channel].warn_if_unmapped()
            return
        if key in self._config.get_all_midi_mute_mappings() or key in self._config.get_all_media_mappings():
            return
        if cc in (self._config.profile_midi_next_cc, self._config.profile_midi_prev_cc):
            return
        if self._profile_manager is not None and cc in self._profile_manager.direct_cc_map:
            return
        bound_cc, bound_channel = self._config.get_crossfader_midi_binding()
        if self._config.get_crossfader_enabled() and key == (bound_channel, bound_cc):
            return
        message = (
            f"Unassigned MIDI input: channel {midi_channel + 1}, CC {cc}. "
            "Open Edit Channels and use a channel's volume Learn button to assign this control."
        )
        self._show_volume_warning(
            "Unassigned MIDI control", f"Channel {midi_channel + 1}, CC {cc}"
        )
        now = time.monotonic()
        last = self._unassigned_midi_warning_times.get(key)
        if last is None or now - last >= 5.0:
            logger.warning("%s", message)
            self._unassigned_midi_warning_times[key] = now

    @pyqtSlot(str, str)
    @_slot_guard
    def _show_volume_warning(self, title: str, detail: str) -> None:
        self._volume_warning_overlay.notify(title, detail, self.screen())

    @pyqtSlot(int)
    @_slot_guard
    def on_channel_count_changed(self, n: int) -> None:
        if n == self._config.hw_channel_count:
            return
        logger.debug("Channel count changed to %d – rebuilding GUI", n)
        self._config.num_channels = n
        self._config.save()
        self._rebuild_channels()
        self.refresh_layout()

    @pyqtSlot(int, list)
    @_slot_guard
    def _on_mapping_changed(self, channel_index: int, _names: list[str]) -> None:
        """
        Refresh ALL channels when a mapping changes, so the + App menus
        immediately reflect the new exclusivity rules.
        """
        for ch in self._channels:
            ch.refresh()

    @pyqtSlot(str, bool)
    @_slot_guard
    def _on_routing_pause_changed(self, app_name: str, _paused: bool) -> None:
        """Refresh every shared row for an app whose routing pause changed."""
        needle = app_name.lower()
        for channel in self._channels:
            if any(name.lower() == needle for name in self._config.get_app_names(channel.channel_index)):
                channel.refresh()

    @pyqtSlot(int, bool)
    @_slot_guard
    def on_mute_state_changed(self, channel_index: int, is_muted: bool) -> None:
        if self._mixer.is_remote:
            return
        if 0 <= channel_index < len(self._channels):
            self._channels[channel_index].set_mute_state(is_muted)

    def open_settings(self) -> None:
        """Open the settings panel (called from tray icon)."""
        self._toggle_settings_btn.setChecked(True)

    @pyqtSlot(bool)
    @_slot_guard
    def _on_settings_toggled(self, checked: bool) -> None:
        self._toggle_settings_btn.setArrowType(Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow)
        self._toggle_settings_btn.setAccessibleDescription("Expanded" if checked else "Collapsed")
        self.settings_panel.setVisible(checked)
        self._side_panel.setVisible(checked)
        self.settings.setValue("sidebar/visible", checked)
        self._fit_side_panel_width()

    @pyqtSlot(bool)
    @_slot_guard
    def _on_pin_toggled(self, checked: bool) -> None:
        self._config.stay_open = checked
        self._config.save()
        logger.debug("Stay Open (Pin) toggled: %s", checked)

    @pyqtSlot(bool)
    @_slot_guard
    def _on_window_decorations_changed(self, enabled: bool) -> None:
        if enabled == self._show_window_decorations:
            return
        was_visible = self.isVisible()
        geometry = QRect(self.geometry())
        if enabled:
            self._frameless_geometry = geometry
            self.settings.setValue("window/frameless_geometry", geometry)
        elif self._frameless_geometry is not None:
            geometry = QRect(self._frameless_geometry)
        was_preventing_resizing = self._prevent_resizing
        if was_preventing_resizing:
            self._set_prevent_resizing(False)

        self._show_window_decorations = enabled
        window_flags = Qt.WindowType.Tool
        if enabled:
            window_flags |= (
                Qt.WindowType.WindowTitleHint
                | Qt.WindowType.WindowSystemMenuHint
                | Qt.WindowType.WindowCloseButtonHint
            )
        else:
            window_flags |= Qt.WindowType.FramelessWindowHint
        self.setWindowFlags(window_flags)
        self.setGeometry(geometry)
        self.settings_panel.set_prevent_moving_supported(not enabled or is_windows())
        if was_visible:
            self.show()
        if was_preventing_resizing:
            self._set_prevent_resizing(True)

    @pyqtSlot(bool)
    @_slot_guard
    def _on_prevent_moving_changed(self, prevented: bool) -> None:
        self._prevent_moving = prevented

    @pyqtSlot(bool)
    @_slot_guard
    def _on_prevent_resizing_changed(self, prevented: bool) -> None:
        self._set_prevent_resizing(prevented)

    def _set_prevent_resizing(self, prevented: bool) -> None:
        if prevented == self._prevent_resizing:
            return
        self._prevent_resizing = prevented
        if prevented:
            self._unlocked_window_constraints = (self.minimumSize(), self.maximumSize())
            self._resize_lock_compact_mode = self._config.compact_mode
            self.setFixedSize(self.size())
            self._size_grip.setVisible(False)
            return

        if self._unlocked_window_constraints is not None:
            minimum, maximum = self._unlocked_window_constraints
            self.setMaximumSize(maximum)
            self.setMinimumSize(minimum)
        if self._resize_lock_compact_mode != self._config.compact_mode:
            self.setMaximumSize(QSize(16777215, 16777215))
            self.setMinimumSize(400, WINDOW_MIN_HEIGHT)
        self._unlocked_window_constraints = None
        self._resize_lock_compact_mode = None
        self._size_grip.setVisible(not self._config.compact_mode)
        self._place_size_grip()

    @pyqtSlot(bool)
    @_slot_guard
    def _on_compact_toggled(self, checked: bool) -> None:
        if checked:
            # Remember current height before hiding content
            self._pre_compact_height = self.height()
        self._config.compact_mode = checked
        if checked:
            self.settings_panel.set_prevent_resizing_supported(False)
        for w in self._channels:
            w.set_compact_mode(checked)
        self._update_channel_row_minimums()
        if hasattr(self, "_add_midi_btn"):
            if self._mixer.is_remote:
                has_midi = any(widget.is_midi_channel for widget in self._channels)
                self._add_midi_btn.setVisible(self._mixer.supports_midi and not checked)
                self._edit_midi_btn.setVisible(has_midi and not checked)
            else:
                self._add_midi_btn.setVisible(not checked)
                self._edit_midi_btn.setVisible(not checked)
            self._sync_mixer_controls_visibility()
        if checked:
            # Tighten margins and spacing in compact mode; hide grip to save space
            self._root_layout.setContentsMargins(*COMPACT_ROOT_MARGINS)
            self._root_layout.setSpacing(ROOT_SPACING)
            self._size_grip.setVisible(False)
            # Keep the same resize floor in both modes.
            if not self._prevent_resizing:
                self.setMinimumHeight(WINDOW_MIN_HEIGHT)

            # Shrink to fit, then release the temporary fixed-height constraint.
            def _do_compact_resize():
                if self._prevent_resizing or not self._config.compact_mode:
                    return
                QApplication.processEvents()
                m = self._root_layout.contentsMargins()
                sp = self._root_layout.spacing()
                chrome_h = self.height() - self._channel_scroll.height() - m.top() - m.bottom() - sp
                # Wrapped warnings can be taller than a strip's unconstrained size hint.
                ch_h = max(
                    (
                        max(channel.sizeHint().height(), channel.layout().totalHeightForWidth(channel.width()))
                        for channel in self._channels
                    ),
                    default=200,
                )
                scrollbar = self._channel_scroll.horizontalScrollBar()
                if scrollbar.isVisible():
                    ch_h += scrollbar.sizeHint().height()
                h = m.top() + chrome_h + sp + ch_h + m.bottom()
                logger.debug("Compact resize: chrome=%d ch=%d → h=%d", chrome_h, ch_h, h)
                # setFixedHeight forces the resize even if the WM ignores resize()
                self.setFixedHeight(h)

                # Immediately release fixed constraint so user can still resize larger
                def _release_height_constraint() -> None:
                    if not self._config.compact_mode:
                        return
                    self.setMinimumHeight(WINDOW_MIN_HEIGHT)
                    self.setMaximumHeight(16777215)

                QTimer.singleShot(0, _release_height_constraint)

            QTimer.singleShot(0, _do_compact_resize)
        else:
            # Restore normal margins, spacing, grip and minimum height
            self._root_layout.setContentsMargins(*ROOT_MARGINS)
            self._root_layout.setSpacing(ROOT_SPACING)
            self._size_grip.setVisible(not self._prevent_resizing)
            self._place_size_grip()
            if not self._prevent_resizing:
                self.setMinimumHeight(WINDOW_MIN_HEIGHT)

            def _restore_normal_size() -> None:
                if self._config.compact_mode:
                    return
                saved = getattr(self, "_pre_compact_height", None)
                if saved:
                    self.resize(self.width(), saved)
                self.settings_panel.set_prevent_resizing_supported(True)

            QTimer.singleShot(0, _restore_normal_size)
        logger.debug("Compact mode toggled: %s", checked)

    def _apply_mixer_color_visibility(self, enabled: bool) -> None:
        for channel in self._channels:
            channel.set_show_mixer_colors(enabled)

    @_slot_guard
    def _on_palette_changed(self, _palette=None) -> None:
        """
        Called by Qt when the system theme changes (dark ↔ light or accent changes).
        Re-apply the glass look and our dynamic styling hooks.
        """
        logger.debug("System palette changed – repainting and syncing theme")

        # 2. Update window background (transparency)
        self._apply_transparency()

        # 3. Cascade redraws to all channels (Labels, etc.)
        for ch in self._channels:
            ch.refresh_theme()

        self.repaint()

    @pyqtSlot()
    @_slot_guard
    def _on_settings_updated(self) -> None:
        if self._mixer.is_remote:
            self._apply_transparency()
            self._update_remote_banner()
            for channel in self._channels:
                channel.update_settings()
            return
        # 1. Rebuild channels if mode or count changed
        mode_changed = self._last_mode != self._config.input_mode
        # In USB mode MIDI widgets are not built, so compare against hw count only.
        expected_widgets = (
            self._config.hw_channel_count if self._config.input_mode == "usb" else self._config.num_channels
        )
        count_changed = len(self._channels) != expected_widgets

        expected_order = (
            self._profile_manager.get_channel_order()
            if self._profile_manager is not None
            else [widget.channel_index for widget in self._channels]
        )
        widget_ids = {widget.channel_index for widget in self._channels}
        expected_visual_order = [channel_id for channel_id in expected_order if channel_id in widget_ids]
        expected_visual_order.extend(
            channel_id for channel_id in sorted(widget_ids) if channel_id not in expected_visual_order
        )
        order_changed = self._visual_channel_order() != expected_visual_order

        if mode_changed or count_changed or order_changed:
            logger.debug("Mode or count changed (%s -> %s) – rebuilding GUI",
                        self._last_mode, self._config.input_mode)
            self._last_mode = self._config.input_mode
            self._rebuild_channels()

        # 2. Centralized UI refresh and mode-specific state
        self.refresh_layout(sync_hardware=mode_changed or count_changed)

        # 3. Update existing widgets
        for ch in self._channels:
            ch.update_settings()
        self.refresh_crossfader_ui()

    def refresh_layout(self, *, sync_hardware: bool = False) -> None:
        """
        Centralized UI refresh logic for input modes (usb, hybrid, midi_only).
        """
        self.refresh_crossfader_ui()
        if self._mixer.is_remote:
            compact = self._config.compact_mode
            for widget in self._channels:
                widget.setVisible(True)
                widget.set_compact_mode(compact)
            has_midi = any(widget.is_midi_channel for widget in self._channels)
            self._add_midi_btn.setVisible(self._mixer.supports_midi and not compact)
            self._add_midi_btn.setEnabled(
                self._mixer.editing_allowed
                and not self._remote_view_unavailable()
                and not self._mixer.is_pending("channels")
            )
            self._add_midi_btn.setToolTip("Add a MIDI-controlled channel.")
            self._edit_midi_btn.setVisible(has_midi and not compact)
            self._sync_mixer_controls_visibility()
            self._sync_channel_setup_controls()
            if self.layout():
                self.layout().activate()
            self._update_empty_state()
            return
        mode = self._config.input_mode
        logger.debug("Centralized UI refresh for mode: %s", mode)

        # 1. Thread Management & App Cleanup
        if mode == "usb":
            # MidiThread handles USB-idle internally via set_mode() (called via
            # config.settings_changed signal in main.py).  We do NOT stop/start
            # the thread here so the ALSA virtual port stays alive across mode
            # switches and doesn't accumulate duplicate ports.

            # Inactive MIDI channel mappings are kept (they belong to the
            # profile); ConfigManager's app lookups ignore inactive channels.

            # FULL PURGE of MIDI widgets from memory/UI
            remaining_channels = []
            for widget in self._channels:
                if widget.is_midi_channel:
                    logger.debug("Purging MIDI widget: index=%d", widget.channel_index)
                    self._ch_layout.removeWidget(widget)
                    widget.deleteLater()
                else:
                    remaining_channels.append(widget)
            self._channels = remaining_channels
        # Note: the MIDI thread is started by main.py *after* all signal
        # connections are wired.  Do not call self._midi.start() here — if
        # the thread were started before status_changed is connected to the
        # settings panel the initial "Connected" status would be emitted with
        # no listener and the GUI would permanently show "MIDI: Offline".

        # 2. USB specific logic
        if mode in ("usb", "hybrid") and self._arduino:
            if not self._arduino.isRunning():
                try:
                    logger.debug("Attempting to restart Arduino thread for %s mode", mode)
                    self._arduino.start()
                except Exception as exc:
                    logger.error("Failed to start Arduino thread: %s", exc)

        # 3. Universal Synchronization
        # Push ANY change to Backend + UI immediately
        if sync_hardware:
            self.sync_ui_to_hardware()

        # 4. Visibility logic (Clean Hide/Show)
        if hasattr(self, "_add_midi_btn"):
            _compact = self._config.compact_mode
            self._add_midi_btn.setVisible(not _compact)
            self._edit_midi_btn.setVisible(not _compact)
            self._sync_local_add_channel_state()
            self._sync_mixer_controls_visibility()
            self._sync_channel_setup_controls()

        for widget in self._channels:
            is_midi = widget.is_midi_channel
            if mode == "usb":
                # Hide MIDI, show USB
                widget.setVisible(not is_midi)
            elif mode == "midi_only":
                # Hide USB, show MIDI
                widget.setVisible(is_midi)
            else:
                # Hybrid: show all
                widget.setVisible(True)

        # 4. Layout Stabilization
        self._update_empty_state()
        if self.layout():
            self.layout().activate()

    def _remote_view_unavailable(self) -> bool:
        return self._mixer.is_remote and (
            not self._mixer.active
            or self._mixer.sync_status not in {"Connected", "Read-only"}
        )

    def _update_empty_state(self) -> None:
        remote_unavailable = self._remote_view_unavailable()
        if remote_unavailable:
            status, detail = self.settings_panel.remote_mixer_status
            if not self._config.remote_midi_send_enabled:
                status = "Disabled"
                detail = "Enable Remote Send in Settings, or select Local to view this computer's mixer."
            elif status == "Connected":
                status, detail = self._mixer.sync_status, self._mixer.sync_detail
            elif "session token does not match" in detail.casefold():
                detail = (
                    "The computers have different remote session information. "
                    "Refresh discovery and reconnect the receiver; restart both NativMix peers if needed."
                )
            self._empty_state.setText(f"Remote mixer: {status}\n{detail}")
        else:
            self._empty_state.setText("No channels in this profile.\nAdd a channel or open Settings for USB setup.")
        has_channels = any(not channel.isHidden() for channel in self._channels)
        self._empty_state.setVisible(remote_unavailable or not has_channels)
        self._channel_scroll.setVisible(has_channels and not remote_unavailable)

    def sync_ui_to_hardware(self) -> None:
        """
        Pull latest volumes from Arduino and MIDI threads and push to Backend + UI.
        Crucial for startup and mode transitions to prevent jumps.
        """
        logger.debug("Universal Volume Sync triggered")
        if self._mixer.is_remote:
            for channel in self._channels:
                channel.set_volume(self._mixer.get_channel_volume(channel.channel_index))
                channel.set_mute_state(self._mixer.is_channel_muted(channel.channel_index))
            return
        mode = self._config.input_mode
        hardware_synced = False

        # 1. Arduino Sync
        # Only if we are in a mode that uses hardware
        if mode in ("usb", "hybrid") and self._arduino:
            try:
                if self._arduino.has_real_data:
                    hw_vols = self._arduino.get_last_volumes()
                    logger.debug("Syncing Arduino volumes: %s", hw_vols)
                    self.on_volumes_changed(hw_vols)
                    self._backend.apply_poti_volumes(hw_vols)
                    hardware_synced = True
                else:
                    logger.debug("Arduino sync: no real data yet – keeping profile/config volumes for UI")
            except Exception as exc:
                logger.error("Arduino sync failed: %s", exc)

        # 2. MIDI Sync
        if mode in ("hybrid", "midi_only") and self._midi:
            try:
                mapped = self._midi.get_mapped_volumes()
                if mapped:
                    logger.debug("Syncing MIDI volumes: %s", mapped)
                    self._backend.apply_midi_volumes(mapped)
                    for ch, vol in mapped:
                        self._config.set_channel_volume(ch, vol)
                        self.on_channel_volume_changed(ch, vol)
                    hardware_synced = True
            except Exception as exc:
                logger.error("MIDI sync failed: %s", exc)

        if not hardware_synced:
            self.sync_sliders_from_config()

    @pyqtSlot(bool)
    @_slot_guard
    def _on_add_midi_clicked(self, checked: bool = False) -> None:
        self._mixer.add_midi_channel()
        # The add_midi_channel method emits settings_changed, which triggers _on_settings_updated,
        # which detects the length difference and rebuilds.

    @pyqtSlot(bool)
    @_slot_guard
    def _on_edit_midi_toggled(self, checked: bool) -> None:
        self._crossfader_bar.set_midi_edit_mode(checked and not self._mixer.is_remote)
        if not checked:
            self._crossfader_midi_learning = False
            self._crossfader_bar.set_learning(False)
        for w in self._channels:
            if w.is_midi_channel and not self._mixer.is_remote:
                w.set_edit_mode(checked)
        self._sync_channel_setup_controls()
        self.settings.setValue('edit_midi_active', checked)

    def _channel_setup_controls_visible(self) -> bool:
        """Setup controls follow Edit Channels; without that toggle they stay visible."""
        if self._mixer.is_remote and not any(widget.is_midi_channel for widget in self._channels):
            return True
        return self._edit_midi_btn.isChecked()

    def _sync_local_add_channel_state(self) -> None:
        """USB channels come from the Arduino, so Add Channel only applies with MIDI enabled."""
        usb_only = self._config.input_mode == "usb"
        self._add_midi_btn.setEnabled(not usb_only)
        self._add_midi_btn.setToolTip(
            "USB channels come from the Arduino. Switch the input mode to Hybrid or MIDI to add channels."
            if usb_only else "Add a MIDI-controlled channel."
        )

    def _sync_channel_setup_controls(self) -> None:
        visible = self._channel_setup_controls_visible()
        for widget in self._channels:
            widget.set_setup_controls_visible(visible)
            if self._mixer.is_remote:
                # Remote strips expose bindings on every channel, gated like the other setup controls.
                widget.set_edit_mode(visible)
        self._update_channel_row_minimums()

    # ------------------------------------------------------------------
    # Multi-select
    # ------------------------------------------------------------------

    @pyqtSlot(int, int)
    @_slot_guard
    def _on_strip_clicked(self, channel_index: int, modifiers_int: int) -> None:
        """Select a strip, toggle with Ctrl, or extend the selection with Shift."""
        ctrl = Qt.KeyboardModifier.ControlModifier.value
        shift = Qt.KeyboardModifier.ShiftModifier.value

        if modifiers_int & shift and self._last_clicked_index >= 0:
            # Range select: find both widget positions in a single pass
            anchor_pos = target_pos = None
            for p, w in enumerate(self._channels):
                if w.channel_index == self._last_clicked_index:
                    anchor_pos = p
                elif w.channel_index == channel_index:
                    target_pos = p
                if anchor_pos is not None and target_pos is not None:
                    break
            if anchor_pos is not None and target_pos is not None:
                lo, hi = sorted((anchor_pos, target_pos))
                for pos in range(lo, hi + 1):
                    w = self._channels[pos]
                    self._selected_channels.add(w.channel_index)
                    w.set_selected(True)
        elif modifiers_int & ctrl:
            # Toggle individual strip
            widget = next(
                (w for w in self._channels if w.channel_index == channel_index),
                None,
            )
            if widget is not None:
                if channel_index in self._selected_channels:
                    self._selected_channels.discard(channel_index)
                    widget.set_selected(False)
                else:
                    self._selected_channels.add(channel_index)
                    widget.set_selected(True)
            self._last_clicked_index = channel_index
        elif self._selected_channels == {channel_index}:
            # A plain click on the only selected strip toggles it off.
            self._selected_channels = set()
            self._last_clicked_index = -1
            for widget in self._channels:
                widget.set_selected(False)
        else:
            self._selected_channels = {channel_index}
            self._last_clicked_index = channel_index
            for widget in self._channels:
                widget.set_selected(widget.channel_index == channel_index)

        self._update_selection_ui()

    def _select_all_channels(self) -> None:
        """Select all visible channel strips (Ctrl+A)."""
        for w in self._channels:
            self._selected_channels.add(w.channel_index)
            w.set_selected(True)
        self._update_selection_ui()

    def _clear_selection(self) -> None:
        """Deselect all channel strips."""
        self._selected_channels.clear()
        self._last_clicked_index = -1
        for w in self._channels:
            w.set_selected(False)
        self._update_selection_ui()

    def _update_selection_ui(self) -> None:
        """Show/hide and relabel bulk-action buttons based on current selection."""
        # Count selected MIDI strips once; used for both buttons.
        midi_count = sum(
            1 for w in self._channels
            if w.channel_index in self._selected_channels and w.is_midi_channel
        )
        show_delete = midi_count > 0
        show_learn = midi_count > 0 and self._midi is not None

        s = "s" if midi_count != 1 else ""
        self._bulk_delete_btn.setVisible(show_delete)
        if show_delete:
            self._bulk_delete_btn.setText(f"Delete {midi_count} channel{s}")

        self._bulk_learn_btn.setVisible(show_learn)
        if show_learn:
            self._bulk_learn_btn.setText(f"Learn {midi_count} channel{s}")
        self._sync_mixer_controls_visibility()

    @_slot_guard
    def _on_bulk_delete(self, checked: bool = False) -> None:
        """Delete all selected MIDI channels after confirmation."""
        midi_widgets = [
            w for w in self._channels
            if w.channel_index in self._selected_channels and w.is_midi_channel
        ]
        if not midi_widgets:
            return
        count = len(midi_widgets)
        s = "s" if count != 1 else ""
        reply = QMessageBox.question(
            self,
            "Delete MIDI Channels",
            f"Delete {count} selected MIDI channel{s}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        # Collect indices and sort descending so removing one doesn't shift others.
        indices = sorted(
            (w.channel_index for w in midi_widgets), reverse=True
        )
        self._clear_selection()
        self._mixer.remove_midi_channels(indices)
        # settings_changed → _on_settings_updated → _rebuild_channels

    @_slot_guard
    def _on_bulk_midi_learn(self, checked: bool = False) -> None:
        """Start volume MIDI-CC learn on all selected MIDI channels."""
        midi_widgets = [
            w for w in self._channels
            if w.channel_index in self._selected_channels and w.is_midi_channel
        ]
        if not midi_widgets:
            return
        # Enable edit mode so the learn buttons become visible on each strip.
        if hasattr(self, '_edit_midi_btn') and not self._edit_midi_btn.isChecked():
            self._edit_midi_btn.setChecked(True)
        self._clear_selection()
        for w in midi_widgets:
            w.start_volume_learn()

    def _populate_profile_combo(self) -> None:
        """Rebuild the profile combo from ProfileManager (blocks signals to avoid loops)."""
        if not hasattr(self, "_profile_combo") or self._profile_manager is None:
            return
        profiles = self._mixer.list_profiles()
        self._profile_combo.blockSignals(True)
        self._profile_combo.clear()
        for p in profiles:
            self._profile_combo.addItem(p["name"], userData=p["id"])
        active_id = self._mixer.active_profile_id
        for i in range(self._profile_combo.count()):
            if self._profile_combo.itemData(i) == active_id:
                self._profile_combo.setCurrentIndex(i)
                break
        self._profile_combo.blockSignals(False)
        if hasattr(self, "_profile_delete_btn"):
            self._profile_delete_btn.setEnabled(
                len(profiles) > 1 and not self._mixer.is_pending("profiles")
            )

    @pyqtSlot(int)
    @_slot_guard
    def _on_profile_selected(self, index: int) -> None:
        if self._mixer is None or index < 0:
            return
        profile_id = self._profile_combo.itemData(index)
        if profile_id and profile_id != self._mixer.active_profile_id:
            if self._mixer.is_remote:
                self._mixer.select_profile(profile_id)
                self._on_profile_changed_externally(self._mixer.active_profile_id)
            else:
                self.profile_switch_requested.emit(profile_id)

    @pyqtSlot(str)
    @_slot_guard
    def _on_profile_changed_externally(self, profile_id: str) -> None:
        """Update combo when profile changes from IPC or MIDI (not from the combo itself)."""
        if not hasattr(self, "_profile_combo"):
            return
        self._profile_combo.blockSignals(True)
        for i in range(self._profile_combo.count()):
            if self._profile_combo.itemData(i) == profile_id:
                self._profile_combo.setCurrentIndex(i)
                break
        self._profile_combo.blockSignals(False)

    @_slot_guard
    def _apply_profile_rename(self) -> None:
        """Debounced rename: save the text currently in the combo as the active profile name."""
        if self._mixer is None or not hasattr(self, "_profile_combo"):
            return
        new_name = self._profile_combo.currentText().strip()
        active_id = self._mixer.active_profile_id
        if new_name and active_id:
            try:
                current_name = self._mixer.load_profile(active_id).get("name", "")
                if new_name != current_name:
                    self._mixer.rename_profile(active_id, new_name)
                    if self._mixer.is_remote:
                        self._populate_profile_combo()
            except Exception:
                logger.exception("Error renaming profile")

    @pyqtSlot(bool)
    @_slot_guard
    def _on_add_profile_clicked(self, checked: bool = False) -> None:
        if self._mixer is None:
            return
        names = {p["name"] for p in self._mixer.list_profiles()}
        n = len(names) + 1
        candidate = f"Profile {n}"
        while candidate in names:
            n += 1
            candidate = f"Profile {n}"
        new_id = self._mixer.create_profile(candidate, self._mixer.hw_channel_count)
        if new_id and not self._mixer.is_remote:
            self.profile_switch_requested.emit(new_id)
            # Defer focus/select until after the event loop processes the switch signal.
            QTimer.singleShot(0, self._focus_profile_name_editor)

    @pyqtSlot(bool)
    @_slot_guard
    def _on_duplicate_profile_clicked(self, checked: bool = False) -> None:
        del checked
        active_id = self._mixer.active_profile_id
        if not active_id:
            return
        names = {profile["name"] for profile in self._mixer.list_profiles()}
        base = f"{self._mixer.active_profile_name} Copy"
        candidate = base
        suffix = 2
        while candidate in names:
            candidate = f"{base} {suffix}"
            suffix += 1
        new_id = self._mixer.duplicate_profile(active_id, candidate)
        if new_id and not self._mixer.is_remote:
            self.profile_switch_requested.emit(new_id)

    @pyqtSlot(bool)
    @_slot_guard
    def _on_delete_profile_clicked(self, checked: bool = False) -> None:
        if self._mixer is None:
            return
        active_id = self._mixer.active_profile_id
        if not active_id:
            return
        if len(self._mixer.list_profiles()) <= 1:
            return
        if self._mixer.is_remote:
            profile_name = self._mixer.active_profile_name
            reply = QMessageBox.question(
                self,
                "Delete Profile",
                f"Delete receiver profile '{profile_name}' permanently?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._mixer.delete_profile(active_id)
        else:
            self.delete_profile_requested.emit(active_id)

    def _focus_profile_name_editor(self) -> None:
        """Focus the profile name field and select all text for quick rename."""
        if not hasattr(self, "_profile_combo"):
            return
        self._profile_combo.setFocus()
        line_edit = self._profile_combo.lineEdit()
        if line_edit is not None:
            line_edit.selectAll()

    def _profile_clone_source(self) -> tuple[int, list[dict]]:
        """Return ``(channel_count, channels)`` to use for cloning a new profile."""
        source_channels = self._config.all_channels()
        source_count_raw = len(source_channels)
        if self._profile_manager is None:
            return source_count_raw, source_channels
        active_id = self._profile_manager.active_profile_id
        if active_id:
            try:
                source_profile = self._profile_manager.load(active_id)
            except Exception:
                logger.exception("Could not load source profile %s for cloning", active_id)
                source_profile = None
            if source_profile is not None:
                source_channels = source_profile.get("channels", [])
                source_count_raw = source_profile.get("channel_count", len(source_channels))
        try:
            source_channel_count = max(0, int(source_count_raw))
        except (TypeError, ValueError):
            source_channel_count = max(0, len(source_channels))
        return source_channel_count, source_channels

    def _apply_transparency(self) -> None:
        """
        Applies a semi-transparent background to the main window.

        Under Fusion (Flatpak), child frames/group boxes otherwise paint opaque
        Window fills — so when transparency is on we force container backgrounds
        transparent. Faders keep their own opaque groove/handle stylesheets.
        """
        transparent = bool(self._config.transparency)
        # WA_TranslucentBackground stays always-on (set at init); only alpha changes.

        sys_color = QApplication.palette().color(QPalette.ColorRole.Window)
        if transparent:
            alpha = 200  # Transparency (semi-transparent, but readable)
        else:
            alpha = 255  # Solid (Standard System-Theme)

        rgba_string = f"rgba({sys_color.red()}, {sys_color.green()}, {sys_color.blue()}, {alpha})"
        if transparent:
            # Keep containers glass-clear; interactive controls (combo/slider via
            # their own styles) stay readable. Do not blanket-clear every QWidget
            # — that would wash out combo popups and buttons.
            style_sheet = (
                f"#MainFrame {{ background-color: {rgba_string}; border-radius: 12px; }}"
                "#MainFrame QFrame,"
                "#MainFrame QGroupBox,"
                "#MainFrame QScrollArea,"
                "#MainFrame QAbstractScrollArea::viewport,"
                "#MainFrame #channels_container,"
                "#MainFrame #app_list_widget {"
                " background-color: transparent;"
                "}"
                "#MainFrame QSlider {"
                " background-color: transparent;"
                "}"
            )
        else:
            style_sheet = f"#MainFrame {{ background-color: {rgba_string}; border-radius: 12px; }}"
        # Re-applying an identical stylesheet repolishes every child and resets custom palettes.
        if self.styleSheet() != style_sheet:
            self.setStyleSheet(style_sheet)

        # Force a repaint to safely apply KWin compositor changes on-the-fly
        self.repaint()

    @pyqtSlot(list)
    @_slot_guard
    def _on_other_apps_changed(self, names: list[str]) -> None:
        """Dynamically updates the tooltip for the 'Other Apps' channel."""
        if self._mixer.is_remote:
            return
        for ch_widget in self._channels:
            ch_widget.set_other_apps_tooltip(names)

    @pyqtSlot(str, str)
    @_slot_guard
    def _on_audio_status_changed(self, status_type: str, message: str) -> None:
        """Forward backend audio status to the settings panel mode badge.

        This slot is always invoked on the GUI thread (connected with
        QueuedConnection) so it is safe to update UI elements directly.
        """
        logger.debug(
            "_on_audio_status_changed: status_type=%r message=%r isVisible=%s",
            status_type, message, self.isVisible(),
        )
        try:
            if hasattr(self, "settings_panel") and hasattr(self.settings_panel, "set_audio_mode"):
                self.settings_panel.set_audio_mode(status_type, message)
        except Exception:
            logger.exception(
                "_on_audio_status_changed: unhandled exception "
                "(status_type=%r message=%r)", status_type, message
            )

    @pyqtSlot(set)
    @_slot_guard
    def _on_unresolved_targets_changed(self, unresolved_targets: set) -> None:
        """Propagate unresolved-target state to all channel widgets."""
        if self._mixer.is_remote:
            return
        for ch_widget in self._channels:
            ch_widget.update_unresolved_state(unresolved_targets)

    @pyqtSlot()
    @_slot_guard
    def _on_target_inventory_changed(self) -> None:
        if not self._mixer.is_remote:
            for channel in self._channels:
                channel._update_target_summary()

    @pyqtSlot(str, bool)
    @_slot_guard
    def _on_capability_changed(self, cap_name: str, supported: bool) -> None:
        """Propagate backend capability probe results to all channel widgets.

        Currently handles ``gain_control_supported``: when False, every channel
        strip disables its volume slider and shows a warning badge so the user
        knows that no effective gain backend is available in this runtime.
        """
        if self._mixer.is_remote:
            return
        logger.debug(
            "_on_capability_changed: cap_name=%r supported=%s", cap_name, supported
        )
        if cap_name == "gain_control_supported":
            for ch_widget in self._channels:
                ch_widget.set_gain_control_supported(supported)
        elif cap_name == "v_sink_supported":
            reason = getattr(self._backend, "v_sink_capability_reason", "")
            for ch_widget in self._channels:
                ch_widget.set_v_sink_supported(supported, reason)

    @pyqtSlot()
    @_slot_guard
    def _on_routing_status_changed(self) -> None:
        """Refresh app-row colors when live sink destinations change."""
        for ch_widget in self._channels:
            if not ch_widget._compact_mode:
                ch_widget.refresh_app_routing_styles()

    @pyqtSlot()
    @_slot_guard
    def _on_panic_triggered(self) -> None:
        """Reset all apps to default sink, destroy V-Sinks, clear mappings."""
        if self._mixer.is_remote:
            return
        reply = QMessageBox.question(
            self,
            "Panic Reset",
            "This will destroy all virtual cables, move all apps back to the system default output, "
            "and remove the app assignments from every channel in this profile."
            "\n\nAre you sure?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
        )
        if reply == QMessageBox.StandardButton.Yes:
            # 1. Backend reset
            self._backend.panic_reset()
            # 2. Config purge
            for i in range(self._config.num_channels):
                self._config.set_app_names(i, [])
                self._config.set_v_sink_enabled(i, False)
            self._config.save()
            # 3. GUI refresh
            self._rebuild_channels()
            self._on_master_refresh()
            logger.debug("Panic Reset completed from GUI.")

    @pyqtSlot()
    @_slot_guard
    def _on_master_refresh(self) -> None:
        if self._mixer.is_remote:
            return
        """Fetch real sinks and update the settings panel dropdown."""
        sinks = self._backend.get_real_sinks()
        default = self._backend.get_default_sink_name()
        self.settings_panel.populate_master_outputs(sinks, default)

    @pyqtSlot(str)
    @_slot_guard
    def _on_master_changed(self, sink_name: str) -> None:
        if self._mixer.is_remote:
            return
        """Set the new default sink and route loopbacks."""
        self._backend.set_default_sink_and_move_loopbacks(sink_name)

    # ------------------------------------------------------------------
    # Close → conditionally hide to tray or actually close
    # ------------------------------------------------------------------

    def closeEvent(self, event) -> None:
        self.settings.setValue("geometry", self.saveGeometry())

        # If the Tray Icon called "Quit NativMix", we must accept the event
        # so QApplication.quit() can actually terminate the application.
        if getattr(self, "_force_quit", False):
            logger.debug("MainWindow force-closing, stopping background threads")
            # Block signals before stop() so in-flight emissions during the
            # 2-second graceful-wait window cannot reach already-torn-down slots.
            if self._arduino:
                self._arduino.blockSignals(True)
                self._arduino.stop()
            if self._midi:
                self._midi.blockSignals(True)
                self._midi.stop()
            event.accept()
            return

        # Always accept so the Wayland compositor can proceed (e.g. system shutdown).
        # WA_DeleteOnClose is not set → Qt hides the window, app stays alive via tray.
        event.accept()
        if self._config.stay_open:
            # "Don't Close": re-show in the next event-loop tick so the window
            # stays visible for the user. During system shutdown the event loop
            # exits before the timer fires → window stays hidden → shutdown proceeds.
            QTimer.singleShot(0, self.show)
            logger.debug("Close event accepted, re-showing (Stay Open is ON)")
        else:
            logger.debug("Window closed/hidden to tray (Stay Open is OFF)")

    # ------------------------------------------------------------------
    # Drag & Auto-Hide on Focus Loss (Applet Behavior)
    # ------------------------------------------------------------------

    def mousePressEvent(self, event) -> None:
        """Native Wayland Window Move. No manual coordinate math needed."""
        is_reorder_grip = self._hit_channel_reorder_grip(event.position().toPoint())
        if event.button() == Qt.MouseButton.LeftButton and not is_reorder_grip and not self._prevent_moving:
            if self.windowHandle():
                self.windowHandle().startSystemMove()
        super().mousePressEvent(event)

    def nativeEvent(self, event_type, message):
        if self._prevent_moving and self._show_window_decorations and is_windows():
            import ctypes
            from ctypes import wintypes

            native_message = ctypes.cast(int(message), ctypes.POINTER(wintypes.MSG)).contents
            if native_message.message == 0x0084:  # WM_NCHITTEST
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                def_window_proc = user32.DefWindowProcW
                def_window_proc.argtypes = [
                    wintypes.HWND,
                    wintypes.UINT,
                    wintypes.WPARAM,
                    wintypes.LPARAM,
                ]
                def_window_proc.restype = ctypes.c_ssize_t
                hit_test = def_window_proc(
                    native_message.hwnd,
                    native_message.message,
                    native_message.wParam,
                    native_message.lParam,
                )
                if hit_test == 2:  # HTCAPTION
                    return True, 1  # HTCLIENT: keep titlebar clicks out of the system move path.
        return super().nativeEvent(event_type, message)

    def _hit_channel_reorder_grip(self, position: QPoint) -> bool:
        """Exclude channel gestures from frameless window dragging."""
        widget = self.childAt(position)
        while widget is not None and widget is not self:
            if isinstance(widget, (_ChannelReorderGrip, ChannelWidget)):
                return True
            widget = widget.parentWidget()
        return False

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.ActivationChange:
            active = self.isActiveWindow()
            show_req = getattr(self, "_show_requested", False)
            armed = getattr(self, "_armed_for_autohide", False)
            active_widget = QApplication.activeWindow()
            logger.debug(
                "changeEvent ActivationChange: isActiveWindow=%s _show_requested=%s "
                "armed=%s isVisible=%s activeWindow=%s stay_open=%s",
                active,
                show_req,
                armed,
                self.isVisible(),
                type(active_widget).__name__ if active_widget else None,
                self._config.stay_open,
            )
            if active:
                # Real focus acquired — only then may later focus-loss hide us.
                self._armed_for_autohide = True
            elif not active:
                # Suppress auto-hide while a show request is in flight.
                if show_req:
                    logger.debug("changeEvent: _show_requested active – skipping auto-hide")
                    super().changeEvent(event)
                    return
                # Never got focus since show (common for Tool windows on Hyprland).
                if not armed:
                    logger.debug("changeEvent: not armed for auto-hide – keeping visible")
                    super().changeEvent(event)
                    return
                # Don't hide if a child dialog (e.g. QMessageBox) is currently active
                if active_widget is self or (active_widget is not None and active_widget.parent() is not None):
                    logger.debug("changeEvent: child dialog or self active – keeping visible")
                elif not self._config.stay_open:
                    self._save_geometry()
                    self.hide()
                    logger.debug("Window auto-hidden on focus loss")
        super().changeEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            if self._mute_hotkeys is not None and self._mute_hotkeys.is_learning:
                self._mute_hotkeys.cancel_learn()
            if self._selected_channels:
                self._clear_selection()
            else:
                for ch in self._channels:
                    ch.cancel_learn()
        elif (
            event.key() == Qt.Key.Key_A
            and event.modifiers() & Qt.KeyboardModifier.ControlModifier
        ):
            self._select_all_channels()
        elif event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            if self._selected_channels:
                self._on_bulk_delete()
        super().keyPressEvent(event)

    def moveEvent(self, event) -> None:
        self._save_geometry()
        super().moveEvent(event)

    def resizeEvent(self, event) -> None:
        self._save_geometry()
        super().resizeEvent(event)
        self._update_side_panel_orientation()
        self._place_size_grip()

    def _update_side_panel_orientation(self) -> None:
        """Keep settings left of the mixer, or below it in narrow windows."""
        if not hasattr(self, "_side_layout"):
            return
        narrow = self.width() < SIDE_PANEL_NARROW_WIDTH
        if narrow != self._side_panel_narrow:
            self._side_panel_narrow = narrow
            self._workspace_splitter.setOrientation(Qt.Orientation.Vertical if narrow else Qt.Orientation.Horizontal)
            self._workspace_splitter.insertWidget(1 if narrow else 0, self._side_panel)
            self._fit_side_panel_width()

    def _fit_side_panel_width(self) -> None:
        if not hasattr(self, "_workspace_splitter"):
            return
        if not self._toggle_settings_btn.isChecked():
            return
        self._side_panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        if self._side_panel_narrow:
            self._side_panel.setMinimumWidth(0)
            self._side_panel.setMinimumHeight(80)
            height = min(self._sidebar_height, max(80, self.height() // 2))
            available = self._workspace_splitter.height() - self._workspace_splitter.handleWidth()
            self._workspace_splitter.setSizes([max(0, available - height), height])
        else:
            self._side_panel.setMinimumHeight(0)
            minimum = self.settings_panel.side_rail_width_hint()
            self._side_panel.setMinimumWidth(minimum)
            width = self._sidebar_width
            available = self._workspace_splitter.width() - self._workspace_splitter.handleWidth()
            self._workspace_splitter.setSizes([width, max(0, available - width)])

    @pyqtSlot(int, int)
    @_slot_guard
    def _on_sidebar_resized(self, position: int, index: int) -> None:
        if not self._toggle_settings_btn.isChecked():
            return
        if self._side_panel_narrow:
            self._sidebar_height = self._side_panel.height()
            self.settings.setValue("sidebar/height", self._sidebar_height)
        elif self._toggle_settings_btn.isChecked():
            self._sidebar_width = self._side_panel.width()
            self.settings.setValue("sidebar/width", self._sidebar_width)

    def _place_size_grip(self) -> None:
        grip = getattr(self, "_size_grip", None)
        central = self.centralWidget()
        if grip is None or central is None:
            return
        grip.move(central.width() - grip.width(), central.height() - grip.height())
        grip.raise_()

    @_slot_guard
    def _on_target_button_clicked(self, button: QAbstractButton) -> None:
        self.settings_panel.select_mixer_target(str(button.property("mixerTarget")))
        self._sync_target_switch(self.settings_panel.mixer_target)

    @_slot_guard
    def _sync_target_switch(self, target: str) -> None:
        target_button = self._target_remote_btn if target == "remote" else self._target_local_btn
        if not target_button.isChecked():
            with QSignalBlocker(self._target_group):
                target_button.setChecked(True)
        self._on_remote_mixer_enabled_changed(self._config.remote_midi_send_enabled)

    @_slot_guard
    def _on_remote_mixer_availability_changed(self, available: bool) -> None:
        if self._mixer.is_remote:
            self._update_empty_state()

    @_slot_guard
    def _on_remote_mixer_enabled_changed(self, enabled: bool) -> None:
        self._target_switch.setVisible(enabled or self.settings_panel.mixer_target == "remote")
        self._target_profile_controls.setVisible(
            not self._target_switch.isHidden() or self._profile_manager is not None
        )
        if hasattr(self, "_add_midi_btn"):
            self._sync_mixer_controls_visibility()
        if hasattr(self, "_empty_state") and self._mixer.is_remote:
            self._update_empty_state()

    @_slot_guard
    def _on_remote_mixer_status_changed(self, status: str, detail: str) -> None:
        self._target_remote_btn.setToolTip(f"Remote mixer: {status}\n{detail}")
        if self._mixer.is_remote:
            self._update_empty_state()

    def _sync_mixer_controls_visibility(self) -> None:
        self._mixer_controls.setVisible(any(
            not control.isHidden()
            for control in (
                self._add_midi_btn, self._edit_midi_btn,
                self._bulk_delete_btn, self._bulk_learn_btn,
            )
        ))

    def showEvent(self, event) -> None:
        g = self.geometry()
        logger.debug(
            "showEvent: geometry=(%d,%d %dx%d) isActiveWindow=%s _show_requested=%s",
            g.x(),
            g.y(),
            g.width(),
            g.height(),
            self.isActiveWindow(),
            getattr(self, "_show_requested", False),
        )
        super().showEvent(event)
        self.sync_sliders_from_config()
        # Dirty X11 trick for GNOME: Mutter's smart placement overrides the
        # position set by restoreGeometry(). Capture pos before the compositor
        # moves it and reapply after the placement round-trip (~80 ms).
        if self._has_saved_geometry and (_is_gnome_x11() or _is_kde_x11()):
            target = self.pos()
            QTimer.singleShot(80, lambda: self.move(target))

    def hideEvent(self, event) -> None:
        logger.debug("hideEvent fired (caller will be in traceback if needed)")
        super().hideEvent(event)

    def _save_geometry(self) -> None:
        """Schedule a debounced geometry write (500 ms after the last call)."""
        self._geometry_save_timer.start()  # restarts if already running

    def _flush_geometry(self) -> None:
        """Write the current geometry to QSettings (called by debounce timer)."""
        if self.isVisible():
            self.settings.setValue("geometry", self.saveGeometry())
            logger.debug("Window geometry saved")

    @pyqtSlot(list)
    @_slot_guard
    def on_arduino_crossfader_volumes(self, volumes: list[float]) -> None:
        """USB poti on the crossfader control channel -> crossfader position.

        Runs on the GUI thread (AutoConnection from the Arduino worker
        thread) because this touches GUI state and re-applies gains via
        apply_crossfader_position_external().
        """
        if self._mixer.is_remote or not self._config.get_crossfader_enabled():
            return
        idx = self._config.get_crossfader_usb_channel_index()
        if idx is None or idx < 0 or idx >= len(volumes):
            return
        self.apply_crossfader_position_external(volumes[idx])

    @pyqtSlot(int, int, int)
    @_slot_guard
    def on_midi_cc_for_crossfader(self, midi_channel: int, control_number: int, value: int) -> None:
        """MIDI CC bound to the crossfader -> position (gated while the bar is learning).

        Runs on the GUI thread (AutoConnection from the MIDI worker thread)
        because this touches GUI state and re-applies gains via
        apply_crossfader_position_external().
        """
        if getattr(getattr(self, "_mixer", None), "is_remote", False):
            return
        if self._crossfader_learn_absorb_cc:
            self._crossfader_learn_absorb_cc = False
            return
        if self.is_crossfader_learning() or not self._config.get_crossfader_enabled():
            return
        bound_cc, bound_ch = self._config.get_crossfader_midi_binding()
        if bound_cc is None or control_number != bound_cc or midi_channel != bound_ch:
            return
        self.apply_crossfader_position_external(value / 127.0)

    def persist_active_profile_channels(self) -> None:
        """Write in-memory channel data (labels, mappings, order) to the active profile."""
        if not self._mixer.is_remote and self._profile_manager is not None:
            self._profile_manager.save_current(
                self._config.all_channels(),
                self._profile_manager.get_channel_order(),
                crossfader=self._config.get_crossfader_state(),
            )

    def refresh_crossfader_ui(self) -> None:
        if not hasattr(self, "_crossfader_bar"):
            return
        local = not self._mixer.is_remote
        enabled = local and self._config.get_crossfader_enabled()
        self._crossfader_bar.setVisible(enabled)
        self.settings_panel.set_crossfader_enabled(self._config.get_crossfader_enabled(), editable=local)
        if not local:
            self._crossfader_midi_learning = False
            self._crossfader_learn_absorb_cc = False
            self._crossfader_bar.set_learning(False)
            self._crossfader_bar.set_midi_edit_mode(False)
            return
        self._crossfader_bar.set_position(self._config.get_crossfader_position())
        cc, midi_channel = self._config.get_crossfader_midi_binding()
        self._crossfader_bar.set_midi_label(cc, midi_channel)
        self._crossfader_bar.set_learning(self._crossfader_midi_learning)
        self._crossfader_bar.set_midi_edit_mode(self._edit_midi_btn.isChecked())
        control = self._config.get_crossfader_usb_channel_index() if enabled else None
        self._crossfader_bar.set_control_index(control)
        self._crossfader_bar.set_control_name(self._channel_display_name(control) if control is not None else "")
        self._crossfader_bar.set_side_menu_model(self._crossfader_side_menu_model())
        self._crossfader_bar.set_side_names(*self._crossfader_side_names())
        for channel in self._channels:
            is_control = channel.channel_index == control
            was_control = getattr(channel, "_crossfader_control", False)
            channel._crossfader_control = is_control
            channel._update_target_summary()
            for control_widget in (
                channel._mute_btn, channel._options_btn, channel._invert_action,
                channel._sep, channel._ch_label,
            ):
                control_widget.setEnabled(not is_control)
            channel.set_v_sink_supported(
                channel._v_sink_supported, getattr(channel._backend, "v_sink_capability_reason", "")
            )
            if is_control:
                with QSignalBlocker(channel._slider), QSignalBlocker(channel._knob):
                    channel._slider.setValue(0)
                    channel._knob.setValue(0)
                channel._set_volume_controls_enabled(False)
                channel._level_label.setText("XF")
            elif was_control:
                channel.set_volume(self._config.get_channel_volume(channel.channel_index))
                channel.set_gain_control_supported(channel._gain_control_supported)

    @_slot_guard
    def _set_crossfader_control(self, channel: int | None) -> None:
        if self._mixer.is_remote:
            return
        if channel is not None:
            lost = []
            if self._config.get_app_names(channel):
                lost.append("app assignments")
            if self._config.get_channel_mode(channel) == "hardware" and self._config.get_hardware_id(channel):
                lost.append("hardware target")
            if self._config.is_v_sink_enabled(channel):
                lost.append("V-Sink")
            if lost and not _confirm_destructive(
                self,
                "Use as crossfader control",
                f"Using this channel as the crossfader control will remove its {', '.join(lost)}.",
            ):
                return
        self._config.set_crossfader_usb_channel_index(channel)
        reconcile = getattr(self._backend, "reconcile_v_sinks", None)
        if callable(reconcile):
            reconcile()
        self._on_cross_assignment_changed()

    def _crossfader_side_names(self) -> tuple[list[str], list[str]]:
        """Display names for channels currently assigned to A / B."""
        a: list[str] = []
        b: list[str] = []
        for w in self._channels:
            side = (self._config.get_cross_side(w.channel_index) or "none").lower()
            name = self._channel_display_name(w.channel_index)
            if side == "a":
                a.append(name)
            elif side == "b":
                b.append(name)
        return a, b

    def _channel_display_name(self, index: int) -> str:
        """Mirror ChannelWidget's label fallback: custom label -> MIDI N / CH N."""
        label = self._config.get_channel_label(index)
        if label:
            return label
        for ch_dict in self._config.all_channels():
            if int(ch_dict.get("index", -1)) == index:
                is_midi = bool(ch_dict.get("is_midi", False))
                return f"MIDI {index + 1}" if is_midi else f"CH {index + 1}"
        return f"CH {index + 1}"

    def _crossfader_side_menu_model(self) -> list[tuple[int, str, str]]:
        """Build A/B menu rows from *visible* strips only (same as the mixer).

        USB mode hides MIDI strips in `_rebuild_channels`; the A/B menus must
        follow that list so stale MIDI N entries do not appear.
        """
        return [
            (
                w.channel_index,
                self._channel_display_name(w.channel_index),
                self._config.get_cross_side(w.channel_index),
            )
            for w in self._channels
        ]

    def is_crossfader_learning(self) -> bool:
        """True while the bar is waiting to capture a MIDI CC (gates CC → position)."""
        return self._crossfader_midi_learning

    def apply_crossfader_position_external(self, position: float) -> None:
        """Set position from hardware (USB poti / MIDI CC) and re-apply gains.

        Called on every Arduino tick / MIDI CC for the bound control, which can
        fire far more often than the physical position actually changes (e.g.
        a resting poti still reports the same ADC value each tick). Skip the
        config write, bar repaint, PulseAudio reapply loop, and persist-timer
        restart when the position is effectively unchanged.
        """
        clamped = max(0.0, min(1.0, float(position)))
        if abs(clamped - self._config.get_crossfader_position()) < 0.001:
            return
        self._config.set_crossfader_position(clamped)
        self._crossfader_bar.set_position(clamped)
        self.crossfader_reapply_requested.emit()
        self._crossfader_persist_timer.start()

    @_slot_guard
    def _on_crossfader_position_changed(self, position: float) -> None:
        """User dragged the bar."""
        if self._mixer.is_remote:
            return
        self._config.set_crossfader_position(position)
        self.crossfader_reapply_requested.emit()
        self._crossfader_persist_timer.start()

    @_slot_guard
    def _on_crossfader_enabled_changed(self, enabled: bool) -> None:
        """Settings checkbox toggled the A/B crossfader feature."""
        if self._mixer.is_remote:
            return
        self._config.set_crossfader_enabled(enabled)
        if not enabled:
            self._crossfader_midi_learning = False
            self._crossfader_learn_absorb_cc = False
            self._crossfader_bar.set_learning(False)
            # Restore the normal control strip; keep per-channel sides for re-enable.
            self._config.set_crossfader_usb_channel_index(None)
        # Gains become 1.0 again when disabled → re-apply base volumes.
        self.crossfader_reapply_requested.emit()
        self.refresh_crossfader_ui()
        self.persist_active_profile_channels()
        logger.debug("A/B crossfader enabled: %s", enabled)

    @_slot_guard
    def _on_cross_assignment_changed(self) -> None:
        """A channel changed its A/B side or USB-control assignment."""
        self.persist_active_profile_channels()
        self.crossfader_reapply_requested.emit()
        self.refresh_crossfader_ui()

    @_slot_guard
    def _on_crossfader_side_assignment_toggled(self, side: str, channel_index: int, checked: bool) -> None:
        """A/B assignment from the bar menus — *checked* is the desired on-side state."""
        side = (side or "").lower()
        if self._mixer.is_remote or side not in ("a", "b"):
            return
        # Menu emits desired state at build time (not QAction.isChecked at trigger).
        self._config.set_cross_side(channel_index, side if checked else "none")
        self.persist_active_profile_channels()
        self.crossfader_reapply_requested.emit()
        self.refresh_crossfader_ui()

    @_slot_guard
    def _on_crossfader_learn_requested(self) -> None:
        """Toggle MIDI Learn for the bar (right-click → Learn / Cancel)."""
        if self._mixer.is_remote or not self._config.get_crossfader_enabled():
            return
        self._crossfader_midi_learning = not self._crossfader_midi_learning
        if self._crossfader_midi_learning:
            # Only one Learn target at a time: cancel any channel learns.
            for w in self._channels:
                w.cancel_learn()
        self._crossfader_bar.set_learning(self._crossfader_midi_learning)

    @_slot_guard
    def _on_crossfader_clear_requested(self) -> None:
        """Clear the bar's MIDI binding (right-click → Clear MIDI)."""
        self._crossfader_midi_learning = False
        self._crossfader_learn_absorb_cc = False
        self._config.set_crossfader_midi_binding(None)
        self._crossfader_bar.set_learning(False)
        self._crossfader_bar.set_midi_label(None)
        self.persist_active_profile_channels()
