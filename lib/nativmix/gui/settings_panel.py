"""
Settings sidebar for NativMix, beside the channel sliders.

Provides:
- USB port selector (QComboBox) – only shows ports with real hardware
  (hwid / description not empty). Marks the currently connected port.
- Autostart toggle (QPushButton, checkable) – uses the Background portal in
  Flatpak and native system integration elsewhere.

Design philosophy: ZERO manual colors. 100% native Qt style.
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import Any

import serial.tools.list_ports
from PyQt6.QtCore import (
    QEvent,
    QPoint,
    QRect,
    QSettings,
    QSignalBlocker,
    QSize,
    Qt,
    QTimer,
    pyqtBoundSignal,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import QColor, QMouseEvent, QPalette, QResizeEvent, QStandardItem, QStandardItemModel
from PyQt6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLayoutItem,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from nativmix.gui.media_binding import MediaBindingButton
from nativmix.utils.midi_ports import midi_device_key, normalize_midi_device_name
from nativmix.utils.paths import SERVICE_UNIT as _SERVICE_UNIT
from nativmix.utils.paths import get_autostart_dir as _get_autostart_dir
from nativmix.utils.paths import is_windows
from nativmix.utils.proc_resolver import IS_FLATPAK
from nativmix.utils.qt_utils import _slot_guard
from nativmix.utils.update_checker import update_checks_supported

logger = logging.getLogger(__name__)

_AUTOSTART_DIR = _get_autostart_dir()
_REMOTE_TRUST_WARNING = (
    "Trusted local network only. Remote traffic is unencrypted and unauthenticated; "
    "LAN participants can observe or spoof controller, profile, app, device, mixer-state, and command data. "
    "No Internet support. Do not expose or forward UDP 5004-5005 or TCP 5006."
)


class _ElidedLabel(QLabel):
    """Single-line label that preserves its full text in the tooltip."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__("", parent)
        self._full_text = ""
        self.setText(text)

    def setText(self, text: str | None) -> None:
        self._full_text = text or ""
        self.setAccessibleName(self._full_text)
        self.setToolTip(self._full_text)
        self._update_elision()

    def fullText(self) -> str:
        return self._full_text

    def resizeEvent(self, event: QResizeEvent | None) -> None:
        super().resizeEvent(event)
        self._update_elision()

    def _update_elision(self) -> None:
        available = max(0, self.contentsRect().width())
        QLabel.setText(
            self,
            self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideRight, available),
        )


class _RailHeader(QWidget):
    """Status header of a side-column group; a click anywhere toggles the group."""

    def __init__(self, toggle: QToolButton, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._toggle = toggle

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        if (
            event is not None
            and event.button() == Qt.MouseButton.LeftButton
            and self._toggle.isVisible()
            and self._toggle.isEnabled()
        ):
            self._toggle.click()
            event.accept()
            return
        super().mousePressEvent(event)


class _RailGroup(QFrame):
    """Collapsible side-column group: live status lines above a few quick controls."""

    expanded_changed = pyqtSignal(bool)

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._expanded = True
        self._toggle = QToolButton()
        self._toggle.setAutoRaise(True)
        self._toggle.setCheckable(True)
        self._toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._toggle.setText(title.replace("&", "&&"))
        self._toggle.setAccessibleName(title)
        self._toggle.setToolTip(f"Show or hide {title.lower()} settings")
        self._header = _RailHeader(self._toggle)
        self._status_layout = QVBoxLayout()
        self._status_layout.setContentsMargins(0, 0, 0, 0)
        self._status_layout.setSpacing(0)
        header_layout = QHBoxLayout(self._header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(2)
        header_layout.addWidget(self._toggle)
        header_layout.addLayout(self._status_layout, 1)
        separator = QFrame()
        separator.setFrameShape(QFrame.Shape.HLine)
        separator.setFrameShadow(QFrame.Shadow.Sunken)
        self.body = QWidget()
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(3)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 2)
        outer.setSpacing(2)
        outer.addWidget(separator)
        outer.addWidget(self._header)
        outer.addWidget(self.body)
        self._toggle.clicked.connect(self.set_expanded)
        self._refresh()

    def add_status(self, label: QWidget) -> None:
        self._status_layout.addWidget(label)

    def title(self) -> str:
        return self._toggle.accessibleName()

    def is_expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool) -> None:
        if expanded == self._expanded:
            return
        self._expanded = expanded
        self._refresh()
        self.expanded_changed.emit(expanded)

    def _refresh(self) -> None:
        self._toggle.setChecked(self._expanded)
        self._toggle.setArrowType(Qt.ArrowType.DownArrow if self._expanded else Qt.ArrowType.RightArrow)
        self._toggle.setAccessibleDescription("Expanded" if self._expanded else "Collapsed")
        self.body.setVisible(self._expanded)


class _SideRail(QScrollArea):
    """Scrollable settings groups beside the mixer, or below it in narrow windows."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("mixer_side_rail")
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._content = QWidget()
        self.setWidget(self._content)
        self._layout = QBoxLayout(QBoxLayout.Direction.TopToBottom, self._content)
        self._layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(2)
        self.groups: list[_RailGroup] = []
        self._layout.addStretch(1)

    def add_group(self, group: _RailGroup) -> None:
        self._layout.insertWidget(self._layout.count() - 1, group)
        self.groups.append(group)

    def sizeHint(self) -> QSize:
        return self._content.sizeHint()

    def minimumSizeHint(self) -> QSize:
        return QSize(0, 0)


class _ResponsiveFlowLayout(QLayout):
    """Flow child widgets into as many rows as the current content width requires."""

    def __init__(self, parent: QWidget | None = None, spacing: int = 6, justify: bool = True) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._justify = justify
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(spacing)

    def addItem(self, item: QLayoutItem | None) -> None:
        if item is not None:
            self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QLayoutItem | None:
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation.Horizontal

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        margins = self.contentsMargins()
        content_width = max(0, width - margins.left() - margins.right())
        return margins.top() + self._layout_rows(QRect(0, 0, content_width, 0), test_only=True) + margins.bottom()

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        margins = self.contentsMargins()
        content = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        self._layout_rows(content, test_only=False)

    def sizeHint(self) -> QSize:
        width = sum(self._preferred_width(item) for item in self._visible_items())
        width += self.spacing() * max(0, len(self._visible_items()) - 1)
        return QSize(width, self.heightForWidth(width))

    def minimumSize(self) -> QSize:
        visible = self._visible_items()
        if not visible:
            return QSize()
        return QSize(
            max(item.minimumSize().width() for item in visible),
            max(item.minimumSize().height() for item in visible),
        )

    def _visible_items(self) -> list[QLayoutItem]:
        visible = []
        for item in self._items:
            widget = item.widget()
            if widget is None or not widget.isHidden():
                visible.append(item)
        return visible

    def _preferred_width(self, item: QLayoutItem) -> int:
        if not self._justify:
            return max(item.minimumSize().width(), item.sizeHint().width())
        widget = item.widget()
        sensible_minimum = int(widget.property("responsiveMinimumWidth") or 0) if widget is not None else 0
        return max(item.minimumSize().width(), sensible_minimum)

    def _layout_rows(self, rect: QRect, test_only: bool) -> int:
        rows: list[list[tuple[QLayoutItem, int]]] = []
        current: list[tuple[QLayoutItem, int]] = []
        used = 0
        available = max(1, rect.width())
        for item in self._visible_items():
            preferred = min(self._preferred_width(item), available)
            needed = preferred if not current else self.spacing() + preferred
            if current and used + needed > available:
                rows.append(current)
                current = []
                used = 0
                needed = preferred
            current.append((item, preferred))
            used += needed
        if current:
            rows.append(current)

        y = rect.y()
        for row in rows:
            base_width = sum(width for _item, width in row) + self.spacing() * (len(row) - 1)
            extra, remainder = divmod(max(0, available - base_width), len(row)) if self._justify else (0, 0)
            widths = [width + extra + (1 if index < remainder else 0) for index, (_item, width) in enumerate(row)]
            row_height = max(
                item.heightForWidth(width) if item.hasHeightForWidth() else item.sizeHint().height()
                for (item, _preferred), width in zip(row, widths, strict=True)
            )
            x = rect.x()
            for (item, _preferred), width in zip(row, widths, strict=True):
                if not test_only:
                    widget = item.widget()
                    if widget is not None and widget.property("responsiveAlignRight"):
                        item.setGeometry(QRect(QPoint(rect.x() + available - width, y), QSize(width, row_height)))
                    else:
                        item.setGeometry(QRect(QPoint(x, y), QSize(width, row_height)))
                x += width + self.spacing()
            y += row_height + self.spacing()
        return max(0, y - rect.y() - (self.spacing() if rows else 0))


class _ResponsiveFlow(QWidget):
    def __init__(self, parent: QWidget | None = None, spacing: int = 6, justify: bool = True) -> None:
        super().__init__(parent)
        self._flow = _ResponsiveFlowLayout(self, spacing, justify)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

    def add_layout(self, layout: QLayout, minimum_width: int) -> QWidget:
        group = QWidget(self)
        group.setLayout(layout)
        group.setProperty("responsiveMinimumWidth", minimum_width)
        group.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._flow.addWidget(group)
        return group

    def add_widget(self, widget: QWidget, minimum_width: int, *, align_right: bool = False) -> None:
        widget.setParent(self)
        widget.setProperty("responsiveMinimumWidth", minimum_width)
        widget.setProperty("responsiveAlignRight", align_right)
        self._flow.addWidget(widget)


def _palette_contrast_ratio(first: QColor, second: QColor) -> float:
    def luminance(color: QColor) -> float:
        channels = []
        for value in (color.redF(), color.greenF(), color.blueF()):
            channels.append(value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4)
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]

    lighter, darker = sorted((luminance(first), luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def _apply_remote_status_palette(label: QLabel, status_type: str) -> None:
    label.setProperty("statusType", status_type)
    palette = label.palette()
    background = palette.color(QPalette.ColorRole.Window)
    foreground = palette.color(
        QPalette.ColorRole.Link
        if status_type in {"connecting", "warning", "error_temporary", "error_critical"}
        else QPalette.ColorRole.WindowText
    )
    if _palette_contrast_ratio(foreground, background) < 4.5:
        foreground = palette.color(QPalette.ColorRole.WindowText)
    palette.setColor(QPalette.ColorRole.WindowText, foreground)
    label.setPalette(palette)
    font = label.font()
    font.setBold(status_type not in {"stable", "disabled", "unknown"})
    label.setFont(font)


_AUTOSTART_FILE = _AUTOSTART_DIR / "nativmix.desktop"
_PANIC_BTN_QSS = (
    "QPushButton { color: #ff4444; font-weight: bold;"
    " border: 1px solid rgba(255, 68, 68, 0.3); }"
    " QPushButton:hover { background-color: rgba(255, 68, 68, 0.15); color: #ff6666; }"
)
_BAUD_RATES = [9600, 19200, 38400, 57600, 115200]

# Windows registry key for autostart
_WIN_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_WIN_APP_NAME = "NativMix"


def _is_autostart_enabled_windows() -> bool:
    try:
        import winreg

        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_KEY)
        winreg.QueryValueEx(key, _WIN_APP_NAME)
        winreg.CloseKey(key)
        return True
    except (ImportError, OSError):
        return False


def _enable_autostart_windows() -> bool:
    try:
        import shutil
        import winreg

        exe = shutil.which("nativmix") or os.path.abspath(__import__("sys").argv[0])
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_KEY, 0, winreg.KEY_SET_VALUE)
        winreg.SetValueEx(key, _WIN_APP_NAME, 0, winreg.REG_SZ, f'"{exe}" --hidden')
        winreg.CloseKey(key)
        logger.debug("Windows autostart enabled: %s", exe)
        return True
    except (ImportError, OSError) as exc:
        logger.error("Windows autostart enable failed: %s", exc)
        return False


def _disable_autostart_windows() -> bool:
    try:
        import winreg

        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_KEY, 0, winreg.KEY_SET_VALUE)
        winreg.DeleteValue(key, _WIN_APP_NAME)
        winreg.CloseKey(key)
        logger.debug("Windows autostart disabled")
        return True
    except (ImportError, OSError) as exc:
        logger.error("Windows autostart disable failed: %s", exc)
        return False


def _is_autostart_enabled() -> bool:
    return _AUTOSTART_FILE.exists()


def _enable_autostart() -> bool:
    try:
        from nativmix.utils.paths import get_binary_dir, get_data_dir

        _AUTOSTART_DIR.mkdir(parents=True, exist_ok=True)
        exec_path = get_binary_dir() / "nativmix"
        # Icon: prefer system-installed path, fall back to XDG data dir
        system_icon = Path("/usr/share/nativmix/assets/icon.png")
        local_icon = get_data_dir() / "icon.png"
        icon_path = system_icon if system_icon.exists() else local_icon
        content = f"""[Desktop Entry]
Type=Application
Name=NativMix
Exec={exec_path} --hidden
Icon={icon_path}
"""
        _AUTOSTART_FILE.write_text(content)
        logger.debug("Autostart enabled: created %s", _AUTOSTART_FILE)
        return True
    except OSError as exc:
        logger.error("Autostart enable failed: %s", exc)
        return False


def _disable_autostart() -> bool:
    try:
        _AUTOSTART_FILE.unlink(missing_ok=True)
        logger.debug("Autostart disabled")
        return True
    except OSError as exc:
        logger.error("Autostart disable failed: %s", exc)
        return False


def _systemd_unit_available() -> bool:
    """True wenn app-nativmix.service der systemd --user Instanz bekannt ist."""
    try:
        r = subprocess.run(
            ["systemctl", "--user", "cat", _SERVICE_UNIT],
            capture_output=True,
            timeout=2,
        )
        return r.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def _is_service_enabled() -> bool:
    try:
        r = subprocess.run(
            ["systemctl", "--user", "is-enabled", _SERVICE_UNIT],
            capture_output=True,
            timeout=2,
        )
        return r.stdout.strip() == b"enabled"
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def _enable_service() -> bool:
    try:
        r = subprocess.run(
            ["systemctl", "--user", "enable", _SERVICE_UNIT],
            capture_output=True,
            timeout=5,
        )
        return r.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def _disable_service() -> bool:
    try:
        r = subprocess.run(
            ["systemctl", "--user", "disable", _SERVICE_UNIT],
            capture_output=True,
            timeout=5,
        )
        return r.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def _real_ports() -> list[serial.tools.list_ports_common.ListPortInfo]:
    """Return only ports that appear to have actual hardware attached."""
    result = []
    for info in serial.tools.list_ports.comports():
        hwid = (info.hwid or "").strip()
        desc = (info.description or "").strip()
        # Exclude generic "n/a" placeholders that have no real device
        if hwid and hwid.upper() != "N/A":
            result.append(info)
        elif desc and desc.lower() not in ("n/a", ""):
            result.append(info)
    return result


class SettingsPanel(QGroupBox):
    """
    Toolbar-style group box with port selector and autostart toggle.

    Signals
    -------
    port_changed(str)
        Emitted when the user picks a different serial port.
        Empty string → auto-detect.
    panic_triggered()
        Emitted when the user requests a complete reset.
    debug_refresh_requested()
        Emitted when the user wants to refresh the debug data.
    """

    port_changed = pyqtSignal(str)
    panic_triggered = pyqtSignal()
    midi_panic_triggered = pyqtSignal()
    midi_refresh_requested = pyqtSignal()
    remote_midi_refresh_requested = pyqtSignal()
    master_output_changed = pyqtSignal(str)
    master_refresh_requested = pyqtSignal()
    profile_cc_learn_started = pyqtSignal(str)  # "next", "prev", "direct"
    delete_profile_requested = pyqtSignal(str)  # profile_id to delete
    save_profile_requested = pyqtSignal()  # save current channel state to active profile
    restore_fader_positions_changed = pyqtSignal(bool)  # toggled on/off
    update_checks_changed = pyqtSignal(bool)
    midi_cc_conflicts_changed = pyqtSignal(str)
    mixer_target_changed = pyqtSignal(str)
    remote_mixer_availability_changed = pyqtSignal(bool)
    remote_mixer_enabled_changed = pyqtSignal(bool)
    remote_mixer_status_changed = pyqtSignal(str, str)
    mixer_colors_changed = pyqtSignal(bool)
    mixer_rows_changed = pyqtSignal(int)
    mixer_strips_per_row_changed = pyqtSignal(int)
    mixer_view_changed = pyqtSignal(str)
    window_decorations_changed = pyqtSignal(bool)
    prevent_moving_changed = pyqtSignal(bool)
    prevent_resizing_changed = pyqtSignal(bool)
    crossfader_enabled_changed = pyqtSignal(bool)

    def _configured_remote_role(self) -> str:
        role = getattr(self._config, "remote_midi_role", "off")
        return role if isinstance(role, str) and role in ("off", "send", "receive", "send_receive") else "off"

    def __init__(
        self,
        config,
        connected_port: str | None = None,
        profile_manager=None,
        mixer_facade=None,
        parent=None,
        autostart_portal=None,
        profile_actions_in_toolbar: bool = False,
        gui_settings: QSettings | None = None,
    ) -> None:
        from nativmix.metadata import __version__

        super().__init__("", parent)
        self.setFlat(True)
        self._config = config
        self._gui_settings = gui_settings
        self._preferred_mixer_target = (
            gui_settings.value("mixer/target", "local", type=str) if gui_settings is not None else "local"
        )
        self._mixer_target = (
            self._preferred_mixer_target if self._preferred_mixer_target in ("local", "remote") else "local"
        )
        self._remote_mixer_status = ("Syncing", "Waiting for the receiver's mixer connection.")
        self.sidebar_groups: dict[str, _RailGroup] = {}
        self._profile_manager = profile_manager
        self.profile_cc_learning = False
        self._mixer = mixer_facade
        self._connected_port: str | None = connected_port  # updated by main.py
        self._midi_state_generation = -1
        self._midi_available_ports: list[str] = []
        self._midi_connected_port: str | None = None
        self._remote_midi_state_generation = -1
        self._remote_midi_generations = {"send": -1, "receive": -1}
        self._remote_receive_sync_generation = -1
        self._remote_sync_state_generation = -1
        self._remote_midi_peers: list[dict[str, str]] = []
        self._autostart_portal = autostart_portal

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(4)
        self.connection_status = _SideRail()
        root_layout.addWidget(self.connection_status)
        self._rail_audio_group = self._settings_group("audio", "Audio")
        self._rail_device_group = self._settings_group("controllers", "Controllers")
        self._profile_group = self._settings_group("profiles", "Profile MIDI")
        self._preferences_group = self._settings_group("preferences", "Appearance & behavior")
        audio_layout = self._rail_audio_group.body_layout
        controller_layout = self._rail_device_group.body_layout
        preferences_layout = self._preferences_group.body_layout
        self._compact_cb = QCheckBox("Compact")
        self._compact_cb.setToolTip("Hide app assignments and controls — show faders only.")
        self._compact_cb.setChecked(self._config.compact_mode)
        preferences_layout.addWidget(self._compact_cb)
        preferences_layout.addWidget(QLabel("Channel view"))
        mixer_view_row = QHBoxLayout()
        self._mixer_view_group = QButtonGroup(self)
        self._mixer_view_group.setExclusive(True)
        self._mixer_fader_view_btn = QPushButton("Fader")
        self._mixer_fader_view_btn.setCheckable(True)
        self._mixer_fader_view_btn.setAccessibleName("Show fader channel view")
        self._mixer_fader_view_btn.setToolTip("Show channels with the current vertical faders.")
        self._mixer_knob_view_btn = QPushButton("270° knob")
        self._mixer_knob_view_btn.setCheckable(True)
        self._mixer_knob_view_btn.setAccessibleName("Show 270-degree knob channel view")
        self._mixer_knob_view_btn.setToolTip("Show channels with 270-degree rotary volume controls.")
        self._mixer_view_group.addButton(self._mixer_fader_view_btn, 0)
        self._mixer_view_group.addButton(self._mixer_knob_view_btn, 1)
        mixer_view = gui_settings.value("mixer/view", "fader", type=str) if gui_settings is not None else "fader"
        if mixer_view not in ("fader", "knob"):
            mixer_view = "fader"
        self._mixer_fader_view_btn.setChecked(mixer_view == "fader")
        self._mixer_knob_view_btn.setChecked(mixer_view == "knob")
        self._mixer_view_group.idClicked.connect(
            lambda view_id: self._on_mixer_view_changed("knob" if view_id else "fader")
        )
        mixer_view_row.addWidget(self._mixer_fader_view_btn)
        mixer_view_row.addWidget(self._mixer_knob_view_btn)
        mixer_view_row.addStretch()
        preferences_layout.addLayout(mixer_view_row)
        rows_layout = QHBoxLayout()
        rows_layout.addWidget(QLabel("Rows"))
        self._mixer_rows = QSpinBox()
        self._mixer_rows.setAccessibleName("Mixer rows")
        self._mixer_rows.setRange(1, 256)
        self._mixer_rows.setToolTip("Arrange channels in rows. Scroll vertically if the mixer is too short.")
        rows = gui_settings.value("mixer/rows", 1, type=int) if gui_settings is not None else 1
        self._mixer_rows.setValue(rows)
        self._mixer_rows.valueChanged.connect(self._on_mixer_rows_changed)
        rows_layout.addWidget(self._mixer_rows)
        preferences_layout.addLayout(rows_layout)
        strips_per_row_layout = QHBoxLayout()
        strips_per_row_layout.addWidget(QLabel("Strips per row"))
        self._mixer_strips_per_row = QSpinBox()
        self._mixer_strips_per_row.setAccessibleName("Mixer strips per row")
        self._mixer_strips_per_row.setRange(0, 256)
        self._mixer_strips_per_row.setToolTip("0 means unlimited. Scroll vertically if the mixer is too short.")
        strips_per_row = (
            gui_settings.value("mixer/strips_per_row", 0, type=int)
            if gui_settings is not None else 0
        )
        self._mixer_strips_per_row.setValue(strips_per_row)
        self._mixer_strips_per_row.valueChanged.connect(self._on_mixer_strips_per_row_changed)
        strips_per_row_layout.addWidget(self._mixer_strips_per_row)
        preferences_layout.addLayout(strips_per_row_layout)
        self._show_mixer_colors_cb = QCheckBox("Show mixer colors")
        self._show_mixer_colors_cb.setToolTip("Display saved channel colors on mixer labels and faders.")
        show_colors = gui_settings.value("mixer/show_colors", True, type=bool) if gui_settings is not None else True
        self._show_mixer_colors_cb.setChecked(show_colors)
        self._show_mixer_colors_cb.toggled.connect(self._on_show_mixer_colors_toggled)
        preferences_layout.addWidget(self._show_mixer_colors_cb)
        self._stay_open_cb = QCheckBox("Stay open")
        self._stay_open_cb.setToolTip("Keep the window open instead of hiding to tray on close.")
        self._stay_open_cb.setChecked(self._config.stay_open)
        preferences_layout.addWidget(self._stay_open_cb)
        self._show_window_decorations_cb = QCheckBox("Show titlebar and frame")
        self._show_window_decorations_cb.setToolTip("Use the system titlebar and window frame.")
        show_window_decorations = (
            gui_settings.value("window/show_decorations", False, type=bool)
            if gui_settings is not None else False
        )
        self._show_window_decorations_cb.setChecked(show_window_decorations)
        self._show_window_decorations_cb.toggled.connect(self._on_window_decorations_toggled)
        preferences_layout.addWidget(self._show_window_decorations_cb)
        legacy_prevent_move_resize = (
            gui_settings.value("window/prevent_move_resize", False, type=bool)
            if gui_settings is not None else False
        )
        self._prevent_moving_cb = QCheckBox("Prevent moving")
        self._prevent_moving_cb.setToolTip("Prevent moving the window with the mouse.")
        prevent_moving = (
            gui_settings.value("window/prevent_moving", legacy_prevent_move_resize, type=bool)
            if gui_settings is not None else False
        )
        self._prevent_moving_preference = prevent_moving
        self._prevent_moving_cb.setChecked(prevent_moving)
        self._prevent_moving_cb.toggled.connect(self._on_prevent_moving_toggled)
        preferences_layout.addWidget(self._prevent_moving_cb)
        self._prevent_resizing_cb = QCheckBox("Prevent resizing")
        self._prevent_resizing_cb.setToolTip("Keep the window at its current size.")
        prevent_resizing = (
            gui_settings.value("window/prevent_resizing", legacy_prevent_move_resize, type=bool)
            if gui_settings is not None else False
        )
        self._prevent_resizing_preference = prevent_resizing
        self._prevent_resizing_cb.setChecked(prevent_resizing)
        self._prevent_resizing_cb.toggled.connect(self._on_prevent_resizing_toggled)
        preferences_layout.addWidget(self._prevent_resizing_cb)

        # ── Input Mode & MIDI ──
        input_mode_layout = QVBoxLayout()
        input_mode_layout.setContentsMargins(0, 0, 0, 0)
        input_mode_layout.setSpacing(4)
        input_mode_layout.addWidget(QLabel("Input Mode:"))
        self._input_mode_box = QComboBox()
        self._input_mode_box.addItems(["USB Only (Default)", "USB + MIDI (Hybrid)", "MIDI Only"])
        self._input_mode_box.setToolTip("Select the active control inputs.")
        modes = ["usb", "hybrid", "midi_only"]
        current_mode = self._config.input_mode
        self._input_mode_box.setCurrentIndex(modes.index(current_mode) if current_mode in modes else 0)
        input_mode_layout.addWidget(self._input_mode_box)
        controller_layout.addLayout(input_mode_layout)

        self._midi_device_row = QWidget()
        midi_device_layout = QVBoxLayout(self._midi_device_row)
        midi_device_layout.setContentsMargins(0, 0, 0, 0)
        midi_device_layout.setSpacing(4)
        midi_device_layout.addWidget(QLabel("MIDI Hardware:"))
        self._midi_box = QComboBox()
        self._midi_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._midi_box.setToolTip("Select MIDI input device.")
        self._populate_midi_ports()
        midi_device_controls = QHBoxLayout()
        midi_device_controls.addWidget(self._midi_box)

        midi_refresh_btn = QPushButton("↺")
        midi_refresh_btn.setFixedSize(26, 26)
        midi_refresh_btn.setToolTip("Refresh MIDI ports.")
        midi_refresh_btn.clicked.connect(lambda checked=False: self.midi_refresh_requested.emit())
        midi_device_controls.addWidget(midi_refresh_btn)
        midi_device_layout.addLayout(midi_device_controls)
        controller_layout.addWidget(self._midi_device_row)

        self._midi_status_label = _ElidedLabel("MIDI: Offline")
        self._midi_status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        small_font = self._midi_status_label.font()
        small_font.setPointSize(8)
        self._midi_status_label.setFont(small_font)

        # Audio mode badge — shows "PW-only (Flatpak)" when the PA socket is absent.
        self._audio_mode_label = _ElidedLabel("Audio: waiting for backend")
        self._audio_mode_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        audio_mode_font = self._audio_mode_label.font()
        audio_mode_font.setPointSize(8)
        self._audio_mode_label.setFont(audio_mode_font)
        # Status lines live in the mixer side column; see _build_side_rail().
        self._usb_status_label = _ElidedLabel(
            f"USB: {connected_port}" if connected_port else "USB: Offline"
        )
        self._usb_status_label.setFont(small_font)
        self._usb_status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._midi_fader_feedback_cb = QCheckBox("Sync faders and mute LEDs")
        self._midi_fader_feedback_cb.setAccessibleName("Sync faders and mute LEDs to MIDI controller")
        self._midi_fader_feedback_cb.setToolTip(
            "When enabled, NativMix sends outbound MIDI CC for fader positions and mute state.\n"
            "This also synchronizes stored motor positions for duplicate targets on the controller.\n"
            "When disabled, controller-side switching may recall stale stored positions.\n"
            "Default: off — enable only after verifying your hardware setup."
        )
        self._midi_fader_feedback_cb.setChecked(self._config.midi_fader_feedback)
        self._midi_fader_feedback_cb.toggled.connect(self._on_midi_fader_feedback_toggled)
        controller_layout.addWidget(self._midi_fader_feedback_cb)

        remote_group = self._settings_group("remote", "Remote")
        self._remote_midi_group = remote_group
        remote_layout = remote_group.body_layout
        remote_layout.setContentsMargins(0, 0, 0, 0)
        remote_layout.setSpacing(4)

        remote_role_layout = QHBoxLayout()
        remote_role_layout.setContentsMargins(0, 0, 0, 0)
        remote_role_layout.setSpacing(4)
        self._remote_midi_send_cb = QCheckBox("Send")
        self._remote_midi_receive_cb = QCheckBox("Receive")
        self._remote_midi_send_cb.setChecked(self._config.remote_midi_send_enabled)
        self._remote_midi_receive_cb.setChecked(self._config.remote_midi_receive_enabled)
        self._remote_midi_send_cb.setToolTip(
            "Send mirrors and controls the remote computer's mixer; a physical MIDI controller is optional.\n"
            + _REMOTE_TRUST_WARNING
        )
        self._remote_midi_receive_cb.setToolTip(
            "Receive lets the selected remote computer control this computer's mixer and audio.\n"
            "Local control and remote sending remain available.\n" + _REMOTE_TRUST_WARNING
        )
        remote_role_layout.addWidget(self._remote_midi_send_cb)
        remote_role_layout.addWidget(self._remote_midi_receive_cb)
        remote_layout.addLayout(remote_role_layout)

        sleep_layout = QVBoxLayout()
        sleep_layout.setContentsMargins(0, 0, 0, 0)
        self._prevent_remote_sleep_cb = QCheckBox("Prevent sleep")
        self._prevent_remote_sleep_cb.setChecked(self._config.prevent_remote_sleep)
        self._prevent_remote_sleep_cb.setToolTip(
            "Prevents system suspend in Send or Receive mode while a controller is active\n"
            "(Arduino, MIDI, or a connected remote session). Sleep is allowed when none is active.\n"
            "The screen may still blank, power off, or lock normally."
        )
        self._prevent_remote_sleep_cb.toggled.connect(self._on_prevent_remote_sleep_toggled)
        sleep_layout.addWidget(self._prevent_remote_sleep_cb)
        self._sleep_inhibitor_status_label = _ElidedLabel("Sleep prevention: Off")
        self._sleep_inhibitor_status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        sleep_layout.addWidget(self._sleep_inhibitor_status_label)
        # ── Trusted-LAN remote MIDI controller ───────────────────────────
        configured_remote_name = getattr(self._config, "remote_midi_name", "NativMix")
        if not isinstance(configured_remote_name, str):
            configured_remote_name = "NativMix"
        self._allow_remote_mixer_editing_cb = QCheckBox(
            "Allow profile edits"
        )
        self._allow_remote_mixer_editing_cb.setAccessibleName(
            "Allow connected remote computer to view and edit mixer profiles"
        )
        self._allow_remote_mixer_editing_cb.setChecked(
            bool(getattr(self._config, "allow_remote_mixer_editing", False))
        )
        self._allow_remote_mixer_editing_cb.setToolTip(_REMOTE_TRUST_WARNING)
        self._allow_remote_mixer_editing_cb.toggled.connect(
            self._on_allow_remote_mixer_editing_toggled
        )
        self._remote_midi_mode_hint = QLabel(
            "No hardware required."
        )
        self._remote_midi_mode_hint.setToolTip(
            "Remote mixer control works without hardware in any input mode. "
            "For a physical MIDI controller, choose USB + MIDI or MIDI Only. "
            "Sending and receiving can run together; choose Local or Remote above the mixer "
            "to select the mixer shown and controlled by local MIDI hardware."
        )
        self._remote_midi_mode_hint.setWordWrap(True)
        remote_layout.addWidget(self._remote_midi_mode_hint)

        self._remote_midi_action_row = QWidget()
        remote_actions_layout = QVBoxLayout(self._remote_midi_action_row)
        remote_actions_layout.setContentsMargins(0, 0, 0, 0)
        remote_actions_layout.setSpacing(4)

        self._remote_midi_send_row = QWidget(self._remote_midi_action_row)
        send_layout = QVBoxLayout(self._remote_midi_send_row)
        send_layout.setContentsMargins(0, 0, 0, 0)
        send_layout.addWidget(QLabel("Advertised name:"))
        self._remote_midi_name_edit = QLineEdit(configured_remote_name)
        self._remote_midi_name_edit.setMaxLength(64)
        self._remote_midi_name_edit.setToolTip("Friendly name shown to receiving NativMix computers on this LAN.")
        send_layout.addWidget(self._remote_midi_name_edit)
        remote_actions_layout.addWidget(self._remote_midi_send_row)

        self._remote_midi_receive_row = QWidget(self._remote_midi_action_row)
        receive_layout = QVBoxLayout(self._remote_midi_receive_row)
        receive_layout.setContentsMargins(0, 0, 0, 0)
        receive_layout.addWidget(QLabel("Remote computer:"))
        self._remote_midi_peer_box = QComboBox()
        self._remote_midi_peer_box.setMinimumWidth(110)
        self._remote_midi_peer_box.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self._remote_midi_peer_box.setMinimumContentsLength(4)
        self._remote_midi_peer_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._remote_midi_peer_box.setAccessibleName("Remote controller sender")
        self._remote_midi_peer_box.setAccessibleDescription(
            "Select a discovered NativMix computer for remote mixer control, with or without a MIDI controller."
        )
        self._remote_midi_peer_box.setToolTip(
            "Only NativMix Send sessions discovered on the local network are shown.\n" + _REMOTE_TRUST_WARNING
        )
        receive_layout.addWidget(self._remote_midi_peer_box)
        self._remote_midi_refresh_btn = QPushButton("Refresh")
        self._remote_midi_refresh_btn.setAccessibleName("Refresh remote controllers")
        self._remote_midi_refresh_btn.clicked.connect(
            lambda checked=False: self.remote_midi_refresh_requested.emit()
        )
        receive_layout.addWidget(self._remote_midi_refresh_btn)
        self._remote_midi_connect_btn = QPushButton("Connect")
        self._set_remote_connect_action(False)
        self._remote_midi_connect_btn.clicked.connect(self._on_remote_midi_connect_clicked)
        receive_layout.addWidget(self._remote_midi_connect_btn)
        remote_actions_layout.addWidget(self._remote_midi_receive_row)

        self._remote_sync_status_label = _ElidedLabel("Mixer sync: Permission disabled")
        self._remote_sync_status_label.setMinimumWidth(110)
        self._remote_sync_status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        remote_actions_layout.addWidget(self._remote_sync_status_label)
        self._remote_receive_sync_status_label = _ElidedLabel("Receive mixer sync: Permission disabled")
        self._remote_receive_sync_status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        remote_actions_layout.addWidget(self._remote_receive_sync_status_label)
        remote_layout.addWidget(self._remote_midi_action_row)
        remote_layout.addWidget(self._allow_remote_mixer_editing_cb)

        self._remote_midi_status_label = _ElidedLabel("Remote controller: Off")
        self._remote_midi_status_label.setAccessibleName("Remote controller status")
        remote_layout.addWidget(self._remote_midi_status_label)
        remote_layout.addLayout(sleep_layout)

        self._remote_name_debounce_timer = QTimer(self)
        self._remote_name_debounce_timer.setSingleShot(True)
        self._remote_name_debounce_timer.setInterval(500)
        self._remote_name_debounce_timer.timeout.connect(self._apply_remote_midi_name)

        # ── Routing Owner ──────────────────────────────────────────────────────
        routing_layout = QVBoxLayout()
        routing_layout.setContentsMargins(0, 0, 0, 0)
        routing_layout.setSpacing(4)

        routing_layout.addWidget(QLabel("Routing Owner:"))
        self._routing_owner_box = QComboBox()
        for label, owner in (
            ("Auto", "auto"),
            ("NativMix", "nativmix"),
            ("Easy Effects", "easyeffects"),
            ("None", "none"),
        ):
            self._routing_owner_box.addItem(label, owner)
        self._routing_owner_box.setToolTip(
            "Controls which application manages audio routing.\n"
            "Auto: selects a usable owner at runtime without changing this preference.\n"
            "NativMix: NativMix may create V-Sinks and auto-route app streams.\n"
            "Easy Effects: use its detected processing sink; NativMix will not create competing routes.\n"
            "None: disable automatic routing; direct writable volume targets remain available.\n"
            "The status shows the saved preference and the effective runtime owner separately."
        )
        current_owner = self._config.routing_owner
        idx = self._routing_owner_box.findData(current_owner)
        self._routing_owner_box.setCurrentIndex(idx)
        self._routing_owner_box.currentIndexChanged.connect(self._on_routing_owner_changed)
        routing_layout.addWidget(self._routing_owner_box)

        self._routing_owner_badge = _ElidedLabel()
        self._routing_owner_badge.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._routing_owner_badge.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        badge_font = self._routing_owner_badge.font()
        badge_font.setPointSize(8)
        self._routing_owner_badge.setFont(badge_font)
        self.set_routing_owner_status(current_owner, None, "Waiting for audio backend")
        routing_layout.addWidget(self._routing_owner_badge)
        routing_layout.addStretch()

        audio_layout.addLayout(routing_layout)

        # ── USB Port & Autostart ──
        self._usb_port_row = QWidget()
        top_layout = QVBoxLayout(self._usb_port_row)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(4)

        top_layout.addWidget(QLabel("USB Port:"))

        self._port_debounce_timer = QTimer(self)
        self._port_debounce_timer.setSingleShot(True)
        self._port_debounce_timer.setInterval(500)

        self._port_box = QComboBox()
        self._port_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._port_box.setEditable(True)
        self._port_box.setToolTip(
            "Select or manually enter a USB port path.\n"
            "Examples: /dev/ttyUSB0, /dev/ttyACM0, /dev/deej (symlinked device)\n"
            "Leave empty or select 'Auto-detect' for automatic discovery."
        )
        self._populate_ports()
        port_controls = QHBoxLayout()
        port_controls.addWidget(self._port_box)

        refresh_btn = QPushButton("↺")
        refresh_btn.setFixedSize(26, 26)
        refresh_btn.setToolTip("Refresh USB ports.")
        refresh_btn.clicked.connect(lambda checked=False: self._populate_ports())
        port_controls.addWidget(refresh_btn)
        top_layout.addLayout(port_controls)

        self._use_windows_autostart: bool = is_windows()
        self._use_portal_autostart: bool = IS_FLATPAK and not self._use_windows_autostart
        self._use_systemd: bool = False
        if self._use_windows_autostart:
            _autostart_on = _is_autostart_enabled_windows()
            _suffix = " (Registry)"
            _tip = "Autostart via Windows registry (HKCU\\...\\Run)."
        elif self._use_portal_autostart:
            if self._autostart_portal is None:
                from nativmix.utils.portal_autostart import PortalAutostart

                self._autostart_portal = PortalAutostart(self)
            self._autostart_portal.finished.connect(self._on_portal_autostart_finished)
            _autostart_on = self._config.portal_autostart_enabled
            _suffix = " (Portal)"
            _tip = (
                "Autostart via the XDG Desktop Background portal.\n"
                "The displayed state is the last request confirmed by the portal."
            )
        else:
            self._use_systemd = _systemd_unit_available()
            if self._use_systemd and _AUTOSTART_FILE.exists():
                # Migration: XDG-Datei vorhanden aber systemd verfügbar → einmalig migrieren
                if not _is_service_enabled():
                    _enable_service()
                    logger.info("Migrated autostart from XDG to systemd user service")
                _disable_autostart()  # .desktop Datei entfernen
            _autostart_on = _is_service_enabled() if self._use_systemd else _is_autostart_enabled()
            _suffix = " (systemd)" if self._use_systemd else ""
            _tip = (
                "Autostart via systemd user service."
                if self._use_systemd
                else "Autostart via XDG (~/.config/autostart/)."
            )
        self._autostart_btn = QPushButton(f"Autostart: {'ON' if _autostart_on else 'OFF'}{_suffix}")
        self._autostart_btn.setCheckable(True)
        self._autostart_btn.setChecked(_autostart_on)
        self._autostart_btn.setToolTip(_tip)
        self._autostart_btn.toggled.connect(self._on_autostart_toggled)
        controller_layout.addWidget(self._usb_port_row)

        autostart_layout = QHBoxLayout()
        autostart_layout.setContentsMargins(0, 0, 0, 0)
        autostart_layout.addWidget(self._autostart_btn)
        preferences_layout.addLayout(autostart_layout)

        # ── Baud Rate ──
        baud_layout = QHBoxLayout()
        baud_layout.setContentsMargins(0, 0, 0, 0)
        baud_layout.setSpacing(4)

        baud_layout.addWidget(QLabel("Baud Rate:"))

        self._baud_box = QComboBox()
        self._baud_box.setToolTip(
            "Serial baud rate for the Arduino connection.\nMust match the value in your Arduino sketch (default: 9600)."
        )
        for rate in _BAUD_RATES:
            self._baud_box.addItem(str(rate), userData=rate)
        _saved_baud = self._config.baud_rate
        _baud_idx = next((i for i, r in enumerate(_BAUD_RATES) if r == _saved_baud), 0)
        self._baud_box.setCurrentIndex(_baud_idx)
        self._baud_box.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        baud_layout.addWidget(self._baud_box)
        baud_layout.addStretch()

        controller_layout.addLayout(baud_layout)

        self._baud_box.currentIndexChanged.connect(self._on_baud_rate_changed)

        self.midi_cc_warning = QLabel()
        self.midi_cc_warning.setObjectName("midi_cc_warning")
        self.midi_cc_warning.setWordWrap(True)
        self.midi_cc_warning.setStyleSheet("color: #b45f00; font-weight: bold;")
        self._profile_group.body_layout.addWidget(self.midi_cc_warning)

        try:
            # ── Master Output (Linux / PipeWire only) ──
            mo_layout = QVBoxLayout()
            mo_layout.setContentsMargins(0, 0, 0, 0)
            mo_layout.setSpacing(4)
            self._master_label = QLabel("Master Output:")
            mo_layout.addWidget(self._master_label)

            self._master_box = QComboBox()
            self._master_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self._master_box.setToolTip("Select system default audio output.")
            self._master_box.activated.connect(self._on_master_selected)
            output_controls = QHBoxLayout()
            output_controls.addWidget(self._master_box)

            self._master_refresh_btn = QPushButton("↺")
            self._master_refresh_btn.setFixedSize(26, 26)
            self._master_refresh_btn.setToolTip("Refresh outputs.")
            self._master_refresh_btn.clicked.connect(
                lambda checked=False: self.master_refresh_requested.emit()
            )
            output_controls.addWidget(self._master_refresh_btn)
            mo_layout.addLayout(output_controls)
            audio_layout.insertLayout(0, mo_layout)
            self._master_label.setVisible(not is_windows())
            self._master_box.setVisible(not is_windows())
            self._master_refresh_btn.setVisible(not is_windows())

            # ── Arduino Fader Curve Intensity ──────────────────────────────────
            fc_layout = QVBoxLayout()
            fc_layout.setContentsMargins(0, 0, 0, 0)
            fc_layout.setSpacing(6)

            self._curve_label = QLabel("Arduino Fader Curve Intensity:")
            fc_layout.addWidget(self._curve_label)

            self._curve_slider = QSlider(Qt.Orientation.Horizontal)
            self._curve_slider.setRange(100, 300)  # maps to 1.00 – 3.00
            self._curve_slider.setSingleStep(1)
            self._curve_slider.setPageStep(10)
            self._curve_slider.setTickInterval(50)
            self._curve_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
            self._curve_slider.setMinimumWidth(100)
            self._curve_slider.setToolTip(
                "Applies only to analog Arduino potentiometer/fader input.\n"
                "MIDI CC input, including AppleMIDI remote-controller values, remains linear and is not transformed.\n"
                "1.0 = Linear | 2.0 = Quadratic (default) | 3.0 = Cubic (most natural)"
            )
            initial_exp = self._config.get_volume_exponent()
            self._curve_slider.setValue(round(initial_exp * 100))
            self._curve_slider.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            fc_layout.addWidget(self._curve_slider)

            self._curve_value_label = QLabel(f"Value: {initial_exp:.2f}")
            self._curve_value_label.setMinimumWidth(70)
            fc_layout.addWidget(self._curve_value_label)

            self._curve_slider.valueChanged.connect(self._on_curve_changed)

            controller_layout.addLayout(fc_layout)

            self._transparency_cb = QCheckBox("Transparency")
            self._transparency_cb.setToolTip("Enable translucent window background.")
            self._transparency_cb.setChecked(self._config.transparency)
            self._transparency_cb.toggled.connect(self._on_transparency_toggled)
            preferences_layout.addWidget(self._transparency_cb)

            self._auto_search_cb = QCheckBox("Auto-discover Device")
            self._auto_search_cb.setToolTip(
                "If enabled, nativmix will search for Arduino devices on startup even if a port is configured.\n"
                "Disable this if you have multiple devices and want to use only the configured port."
            )
            self._auto_search_cb.setChecked(self._config.auto_search_device)
            self._auto_search_cb.toggled.connect(self._on_auto_search_toggled)
            controller_layout.addWidget(self._auto_search_cb)
            self._crossfader_cb = QCheckBox("Enable A/B crossfader")
            self._crossfader_cb.setToolTip("Fade between channels assigned to A and B in the local mixer.")
            self._crossfader_cb.setChecked(self._config.get_crossfader_enabled())
            self._crossfader_cb.toggled.connect(self.crossfader_enabled_changed)
            preferences_layout.addWidget(self._crossfader_cb)

            if update_checks_supported():
                self._update_checks_cb = QCheckBox("Check GitHub for updates")
                self._update_checks_cb.setToolTip(
                    "Opt in to contact GitHub once when NativMix starts and check "
                    "Arthur-D/NativMix releases.\n"
                    "Disabled by default. NativMix does not download or install updates."
                )
                self._update_checks_cb.setChecked(self._config.check_for_updates)
                self._update_checks_cb.toggled.connect(self._on_update_checks_toggled)
                preferences_layout.addWidget(self._update_checks_cb)

            if is_windows():
                appearance_row = QHBoxLayout()
                appearance_row.addWidget(QLabel("Appearance:"))
                self._ui_theme_box = QComboBox()
                self._ui_theme_box.addItem("System", "system")
                self._ui_theme_box.addItem("NativMix", "nativmix")
                self._ui_theme_box.setToolTip(
                    "System keeps the Windows look. NativMix uses a dedicated "
                    "light/dark theme that follows the OS color scheme."
                )
                index = self._ui_theme_box.findData(self._config.ui_theme)
                self._ui_theme_box.setCurrentIndex(index if index >= 0 else 0)
                self._ui_theme_box.currentIndexChanged.connect(self._on_ui_theme_changed)
                appearance_row.addWidget(self._ui_theme_box)
                appearance_row.addStretch()
                preferences_layout.addLayout(appearance_row)

            # ── Profile section (collapsible) ────────────────────────────────
            profile_layout = self._profile_group.body_layout

            self._restore_fader_cb = QCheckBox("Load fader positions on switch")
            self._restore_fader_cb.setToolTip(
                "When switching profiles, immediately apply the saved fader positions.\n"
                "Move any fader to take manual control again.\n"
                "This setting is saved per profile."
            )
            self._restore_fader_cb.toggled.connect(self._on_restore_fader_toggled)
            profile_layout.addWidget(self._restore_fader_cb)

            profile_btn_row = QHBoxLayout()
            profile_btn_row.setContentsMargins(0, 0, 0, 0)
            profile_btn_row.setSpacing(4)

            self._save_profile_btn = QPushButton("Save Profile")
            self._save_profile_btn.setToolTip("Save current channel assignments to the active profile.")
            self._save_profile_btn.clicked.connect(lambda checked=False: self.save_profile_requested.emit())
            self._save_profile_btn.setVisible(not profile_actions_in_toolbar)
            profile_btn_row.addWidget(self._save_profile_btn)

            self._delete_profile_btn = QPushButton("Delete current profile")
            self._delete_profile_btn.setToolTip(
                "Permanently delete the active profile. Cannot delete the last remaining profile."
            )
            self._delete_profile_btn.clicked.connect(self._on_delete_profile_clicked)
            self._delete_profile_btn.setVisible(not profile_actions_in_toolbar)
            profile_btn_row.addWidget(self._delete_profile_btn)

            profile_layout.addLayout(profile_btn_row)

            # ── MIDI Profile Switch ────
            midi_profile_layout = QFormLayout()
            midi_profile_layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
            midi_profile_layout.setContentsMargins(0, 0, 0, 0)

            # Next profile CC
            self._profile_next_cc_label = QLabel("—")
            self._profile_next_learn_btn = QPushButton("Learn")
            self._profile_next_clear_btn = QPushButton("✕")
            self._profile_next_clear_btn.setFixedWidth(24)
            next_row = QHBoxLayout()
            next_row.addWidget(self._profile_next_cc_label)
            next_row.addWidget(self._profile_next_learn_btn)
            next_row.addWidget(self._profile_next_clear_btn)
            midi_profile_layout.addRow("Next profile:", next_row)

            # Prev profile CC
            self._profile_prev_cc_label = QLabel("—")
            self._profile_prev_learn_btn = QPushButton("Learn")
            self._profile_prev_clear_btn = QPushButton("✕")
            self._profile_prev_clear_btn.setFixedWidth(24)
            prev_row = QHBoxLayout()
            prev_row.addWidget(self._profile_prev_cc_label)
            prev_row.addWidget(self._profile_prev_learn_btn)
            prev_row.addWidget(self._profile_prev_clear_btn)
            midi_profile_layout.addRow("Previous profile:", prev_row)

            # Direct CC for active profile
            self._profile_direct_cc_label = QLabel("—")
            self._profile_direct_learn_btn = QPushButton("Learn")
            self._profile_direct_clear_btn = QPushButton("✕")
            self._profile_direct_clear_btn.setFixedWidth(24)
            direct_row = QHBoxLayout()
            direct_row.addWidget(self._profile_direct_cc_label)
            direct_row.addWidget(self._profile_direct_learn_btn)
            direct_row.addWidget(self._profile_direct_clear_btn)
            midi_profile_layout.addRow("This profile (direct):", direct_row)

            # Connect Learn/Clear buttons
            self._profile_next_learn_btn.clicked.connect(lambda checked=False: self._start_profile_cc_learn("next"))
            self._profile_prev_learn_btn.clicked.connect(lambda checked=False: self._start_profile_cc_learn("prev"))
            self._profile_direct_learn_btn.clicked.connect(lambda checked=False: self._start_profile_cc_learn("direct"))
            self._profile_next_clear_btn.clicked.connect(lambda checked=False: self._clear_profile_cc("next"))
            self._profile_prev_clear_btn.clicked.connect(lambda checked=False: self._clear_profile_cc("prev"))
            self._profile_direct_clear_btn.clicked.connect(lambda checked=False: self._clear_profile_cc("direct"))

            profile_layout.addLayout(midi_profile_layout)

            self.active_media_button = None
            if not is_windows():
                media_layout = QFormLayout()
                media_layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
                self.active_media_button = MediaBindingButton(self._config, parent=self)
                media_layout.addRow("Active media play/pause:", self.active_media_button)
                self.media_status = QLabel("Channel play/pause is available in each channel's Edit controls.")
                self.media_status.setWordWrap(True)
                media_layout.addRow(self.media_status)
                profile_layout.addLayout(media_layout)

            # ── Debug Controls (collapsible) ─────────────────────────────────
            self._debug_box = self._settings_group("debug", "Debug")
            debug_layout = self._debug_box.body_layout
            debug_layout.setContentsMargins(5, 5, 5, 5)
            debug_layout.setSpacing(4)

            log_ctrl_layout = QVBoxLayout()
            log_ctrl_layout.setContentsMargins(0, 0, 0, 0)
            log_ctrl_layout.setSpacing(4)

            self._debug_logging_cb = QCheckBox("Debug logging")
            self._debug_logging_cb.setToolTip(
                "Switch log level to DEBUG. Takes effect immediately (early start-up logs require restart)."
            )
            self._debug_logging_cb.setChecked(self._config.debug_logging)
            self._debug_logging_cb.toggled.connect(self._on_debug_logging_toggled)
            log_ctrl_layout.addWidget(self._debug_logging_cb)

            self._open_log_folder_btn = QPushButton("Open Log Folder")
            self._open_log_folder_btn.setToolTip(
                "Open the directory where NativMix stores its log files (in Dolphin or system file manager)."
            )
            self._open_log_folder_btn.clicked.connect(self._open_log_folder)
            log_ctrl_layout.addWidget(self._open_log_folder_btn)

            debug_layout.addLayout(log_ctrl_layout)

            panic_layout = QVBoxLayout()
            panic_layout.setContentsMargins(0, 0, 0, 0)
            panic_layout.setSpacing(4)

            self._panic_btn = QPushButton("⚠ Reset Audio")
            self._panic_btn.setAccessibleName("Reset Audio (Panic)")
            self._panic_btn.setStyleSheet(_PANIC_BTN_QSS)
            self._panic_btn.setToolTip("Evacuate all apps to default output, destroy V-Sinks, reset UI mapping.")
            self._panic_btn.clicked.connect(lambda checked=False: self.panic_triggered.emit())
            self._panic_btn.setVisible(not is_windows())
            panic_layout.addWidget(self._panic_btn)

            self._midi_panic_btn = QPushButton("Reset MIDI")
            self._midi_panic_btn.setStyleSheet(_PANIC_BTN_QSS)
            self._midi_panic_btn.setToolTip("Restart MIDI subsystem and clean up virtual ports.")
            self._midi_panic_btn.clicked.connect(lambda checked=False: self.midi_panic_triggered.emit())
            # Audio panic is V-Sink/Linux-only; MIDI restart is useful on Windows too.
            panic_layout.addWidget(self._midi_panic_btn)

            debug_layout.addLayout(panic_layout)

            # ── About ──
            about_label = QLabel(
                f"NativMix v{__version__}"
                " &nbsp;·&nbsp; "
                'by <a href="https://knoellix.net/">knoelliX</a>'
                ' &nbsp;·&nbsp; '
                '<a href="https://github.com/Arthur-D/NativMix">Arthur-D fork</a>'
                ' &nbsp;·&nbsp; '
                '<a href="https://github.com/Arthur-D/NativMix/issues">Report fork issue</a>'
            )
            about_label.setOpenExternalLinks(True)
            about_label.setWordWrap(True)
            about_label.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
            about_label.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
            about_label.setAlignment(Qt.AlignmentFlag.AlignRight)
            small = about_label.font()
            small.setPointSize(8)
            about_label.setFont(small)
            preferences_layout.addWidget(about_label)

        except Exception:
            logger.exception("Failed to build extended settings UI")

        self._input_mode_box.currentIndexChanged.connect(self._on_input_mode_changed)
        self._midi_box.currentIndexChanged.connect(self._on_midi_device_selected)
        self._remote_midi_send_cb.toggled.connect(self._on_remote_midi_send_toggled)
        self._remote_midi_receive_cb.toggled.connect(self._on_remote_midi_receive_toggled)
        self._remote_midi_name_edit.textChanged.connect(
            lambda _text: self._remote_name_debounce_timer.start()
        )
        self._port_box.currentIndexChanged.connect(self._on_port_selected)
        self._port_box.editTextChanged.connect(self._on_port_text_changed)
        self._port_debounce_timer.timeout.connect(self._apply_port_text)
        self._build_side_rail()
        self._update_hardware_ui_state()
        self._config.settings_changed.connect(self.update_midi_cc_warning)
        if self._profile_manager is not None:
            self._profile_manager.profile_changed.connect(self.update_midi_cc_warning)
            self._profile_manager.profile_content_changed.connect(self.update_midi_cc_warning)
        self.update_midi_cc_warning()
        app = QApplication.instance()
        assert isinstance(app, QApplication)
        palette_changed = getattr(app, "paletteChanged", None)
        if not isinstance(palette_changed, pyqtBoundSignal):
            raise RuntimeError("Qt application does not expose palette change notifications")
        palette_changed.connect(self.refresh_status_theme)

    def refresh_status_theme(self, palette: QPalette | None = None) -> None:
        for label in (
            self._audio_mode_label,
            self._midi_status_label,
            self._remote_midi_status_label,
            self._remote_sync_status_label,
        ):
            status_type = label.property("statusType")
            if isinstance(status_type, str):
                label.setPalette(QApplication.palette())
                _apply_remote_status_palette(label, status_type)

    def update_midi_cc_warning(self, *_args: object) -> None:
        conflicts = self._config.get_midi_cc_conflicts(self._profile_manager)
        lines = [
            f"MIDI channel {channel + 1} / CC {cc}: {', '.join(actions)}"
            for (channel, cc), actions in conflicts.items()
        ]
        self.midi_cc_warning.setText(
            "Warning: overlapping MIDI bindings. Actions may run together; active media takes precedence "
            "over channel media.\n" + "\n".join(lines) if lines else ""
        )
        self.midi_cc_warning.setVisible(bool(lines))
        self.midi_cc_conflicts_changed.emit(self.midi_cc_warning.text())

    # ── Mixer side column ────────────────────────────────────────────────

    def _settings_group(self, key: str, title: str) -> _RailGroup:
        group = _RailGroup(title)
        group.setObjectName(f"sidebar_{key}")
        expanded = False
        if self._gui_settings is not None:
            expanded = self._gui_settings.value(f"sidebar/groups/{key}", False, type=bool)
        group.set_expanded(expanded)
        if self._gui_settings is not None:
            group.expanded_changed.connect(
                lambda value, name=key: self._save_group_expansion(name, value)
            )
        self.sidebar_groups[key] = group
        return group

    def _save_group_expansion(self, key: str, expanded: bool) -> None:
        if self._gui_settings is not None:
            self._gui_settings.setValue(f"sidebar/groups/{key}", expanded)

    def _build_side_rail(self) -> None:
        """Install the original settings controls, with one owner and no mirrored inputs."""
        self._rail_audio_group.add_status(self._audio_mode_label)
        self._rail_device_group.add_status(self._usb_status_label)
        self._rail_device_group.add_status(self._midi_status_label)
        self._rail_remote_group = self._remote_midi_group
        self._rail_remote_label = _ElidedLabel("Remote: Off")
        self._rail_remote_label.setFont(self._audio_mode_label.font())
        self._rail_remote_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._rail_remote_group.add_status(self._rail_remote_label)
        for group in sorted(self.sidebar_groups.values(), key=lambda item: item.title().casefold()):
            self.connection_status.add_group(group)
        for combo in self.findChildren(QComboBox):
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(6)
        self.setMinimumWidth(self.side_rail_width_hint())
        self._side_rail_ready = True
        self._sync_side_rail()

    def side_rail_width_hint(self) -> int:
        """Narrowest column width that keeps every rail control label readable."""
        content_width = max(
            max(group.body.minimumSizeHint().width(), group._header.minimumSizeHint().width())
            for group in self.sidebar_groups.values()
        )
        margins = self.contentsMargins()
        scrollbar_width = self.connection_status.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent)
        return max(200, content_width + margins.left() + margins.right() + scrollbar_width)

    def changeEvent(self, event: QEvent | None) -> None:
        super().changeEvent(event)
        if event is not None and event.type() == QEvent.Type.FontChange and getattr(self, "_side_rail_ready", False):
            self.setMinimumWidth(self.side_rail_width_hint())

    def _sync_side_rail(self) -> None:
        """Update the collapsed remote summary without changing disclosure preferences."""
        if not getattr(self, "_side_rail_ready", False):
            return
        sending = self._remote_midi_send_cb.isChecked()
        receiving = self._remote_midi_receive_cb.isChecked()
        if not sending and not receiving:
            text, status_type = "Remote: Off", "disabled"
        else:
            text = self._remote_midi_status_label.fullText()
            status_type = str(self._remote_midi_status_label.property("statusType") or "stable")
            if not text or text == "Remote controller: Off":
                roles = " + ".join(role for role, on in (("Send", sending), ("Receive", receiving)) if on)
                text = f"Remote: {roles}"
        self._rail_remote_label.setText(text)
        _apply_remote_status_palette(self._rail_remote_label, status_type)

    def populate_master_outputs(self, sinks: list[tuple[str, str]], current: str | None) -> None:
        """Populate the dropdown with (description, name) and set the current default."""
        if is_windows() or getattr(self, "_master_box", None) is None:
            return
        self._master_box.blockSignals(True)
        self._master_box.clear()
        if not sinks:
            self._master_box.addItem("No outputs available — refresh after audio connects", userData=None)

        for desc, name in sinks:
            self._master_box.addItem(desc, userData=name)

        if current:
            idx = self._master_box.findData(current)
            if idx >= 0:
                self._master_box.setCurrentIndex(idx)

        self._master_box.blockSignals(False)
        self._sync_side_rail()

    def set_midi_status(self, status_type: str, message: str) -> None:
        """Keep controller status readable in both native light and dark themes."""
        _apply_remote_status_palette(self._midi_status_label, status_type)
        self._midi_status_label.setText(message)
        self._midi_status_label.setToolTip(message)

    def set_audio_mode(self, status_type: str, message: str) -> None:
        """Show backend state even when settings are closed; retain diagnostic details."""
        _apply_remote_status_palette(self._audio_mode_label, status_type)
        self._audio_mode_label.setText(f"Audio: {message}")
        self._audio_mode_label.setToolTip(
            f"Audio backend mode: {message}\n"
            "PW-only: PulseAudio socket unavailable; using PipeWire-native path only."
            if status_type == "pw_only" else f"Audio backend: {message}"
        )

    # ------------------------------------------------------------------

    def mark_connected_port(self, port: str | None) -> None:
        """Called from main.py when the Arduino connects to update the ★ marker."""
        self._connected_port = port
        self._usb_status_label.setText(f"USB: {port}" if port else "USB: Offline")
        self._populate_ports(restore=port or self._port_box.currentData())

    def _populate_ports(self, restore: str | None = None) -> None:
        """Rebuild port combo box; preserves manually entered custom paths."""
        self._port_box.blockSignals(True)
        if restore is None:
            # Preserve the current text (either from selection or manual entry)
            restore = self._port_box.currentText().strip() or self._config.hardware_port

        self._port_box.clear()
        self._port_box.addItem("Auto-detect", userData=None)

        for info in _real_ports():
            connected = info.device == self._connected_port
            prefix = "★ " if connected else ""
            label = f"{prefix}{info.device}"
            if info.description and info.description.lower() not in ("n/a", ""):
                label += f"  ({info.description})"
            self._port_box.addItem(label, userData=info.device)

        # Restore the previous selection/text, supporting both discovered and custom ports
        if restore:
            # First try to find it in the discovered ports (by data)
            idx = self._port_box.findData(restore)
            if idx >= 0:
                self._port_box.setCurrentIndex(idx)
            else:
                # Not in discovered ports - it's a custom manual entry
                # Set the text directly in the editable combo box
                self._port_box.setEditText(restore)
        else:
            self._port_box.setCurrentIndex(0)  # Auto-detect

        self._port_box.blockSignals(False)

    def _populate_midi_ports(
        self,
        available_names: list[str] | None = None,
        connected_name: str | None = None,
    ) -> None:
        self._midi_box.blockSignals(True)
        self._midi_box.clear()

        from nativmix.hardware.midi import ensure_midi_backend

        # Probe MIDI backend once — used for port enumeration and vport availability check.
        backend = ensure_midi_backend()
        self._midi_backend = backend

        # Virtual Port: hidden on Windows (WinMM has no virtual port support).
        # On Linux with the compatibility fallback, show it but gray it out.
        if not is_windows():
            self._midi_box.addItem("NativMix (Virtual Port)", userData="VIRTUAL_PORT")
            if backend != "rtmidi":
                item: QStandardItem = self._midi_box.model().item(0)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                item.setToolTip(
                    "Virtual MIDI ports require the rtmidi backend.\n"
                    f"The active backend is {backend}.\n"
                    "Install python-rtmidi to enable this option."
                )

        if available_names is None:
            try:
                import mido
                available_names = list(mido.get_input_names())
            except ImportError:
                logger.warning("No MIDI backend available, cannot populate MIDI ports")
                available_names = []
            except Exception as exc:
                logger.error("Error enumerating MIDI ports: %s", exc)
                available_names = []

        restore = normalize_midi_device_name(self._config.midi_device)
        # Default to VIRTUAL_PORT if nothing is set (Linux only; on Windows pick first physical device)
        if not restore:
            restore = "" if is_windows() else "VIRTUAL_PORT"

        # A non-empty connected name only comes from the worker after it has
        # matched and opened the configured target. Do not reinterpret the
        # backend-specific spelling here.
        connected_matches_restore = bool(connected_name)
        seen_keys: set[str] = set()
        for name in available_names:
            if "Midi Through" in name or "NativMix" in name:
                continue
            stable_name = normalize_midi_device_name(name)
            key = midi_device_key(stable_name)
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            if key == midi_device_key(restore):
                label = stable_name if connected_matches_restore else f"{stable_name} (Disconnected)"
                user_data = restore
            else:
                label = stable_name
                user_data = stable_name
            self._midi_box.addItem(label, userData=user_data)

        idx = self._midi_box.findData(restore)
        if idx >= 0:
            self._midi_box.setCurrentIndex(idx)
        else:
            # If a physical device was selected but is now gone, show it as disconnected
            if restore not in ("VIRTUAL_PORT", ""):
                label = restore if connected_matches_restore else f"{restore} (Disconnected)"
                self._midi_box.addItem(label, userData=restore)
                self._midi_box.setCurrentIndex(self._midi_box.count() - 1)
            else:
                # On Windows Virtual Port is not in the list → index 0 is the first physical port.
                # With the compatibility backend, Virtual Port is disabled; skip to the first device.
                _skip_vport = not is_windows() and backend != "rtmidi"
                self._midi_box.setCurrentIndex(1 if _skip_vport and self._midi_box.count() > 1 else 0)

        self._midi_box.blockSignals(False)
        self._sync_side_rail()

    @pyqtSlot(int, str, str, str, list, str)
    def apply_midi_device_state(
        self,
        generation: int,
        status_type: str,
        message: str,
        configured_name: str,
        available_names: list[str],
        connected_name: str,
    ) -> None:
        """Atomically apply a worker-confirmed MIDI inventory and connection state."""
        if generation < self._midi_state_generation:
            logger.debug(
                "Ignoring stale MIDI state generation %d (current=%d)",
                generation,
                self._midi_state_generation,
            )
            return
        if midi_device_key(configured_name) != midi_device_key(self._config.midi_device):
            logger.debug("Ignoring MIDI state for stale configured device %r", configured_name)
            return

        self._midi_state_generation = generation
        self._midi_available_ports = list(available_names)
        self._midi_connected_port = connected_name or None
        self._populate_midi_ports(self._midi_available_ports, self._midi_connected_port)
        self.set_midi_status(status_type, message)

    @pyqtSlot(int, str, str, str, list, str, str)
    def apply_remote_midi_state(
        self,
        generation: int,
        role: str,
        status_type: str,
        message: str,
        peers: list[dict[str, str]],
        selected_peer_id: str,
        connected_peer_id: str,
    ) -> None:
        """Apply one authoritative worker snapshot for discovery and session state."""
        if generation < self._remote_midi_generations.get(role, -1):
            logger.debug(
                "Ignoring stale remote MIDI state generation %d (current=%d)",
                generation,
                self._remote_midi_state_generation,
            )
            return
        enabled = (
            self._config.remote_midi_send_enabled if role == "send"
            else self._config.remote_midi_receive_enabled if role == "receive" else False
        )
        if not enabled or (role == "receive" and selected_peer_id != self._config.remote_midi_peer_id):
            logger.debug("Ignoring remote MIDI state for stale role/peer: %s/%s", role, selected_peer_id)
            return

        self._remote_midi_state_generation = generation
        self._remote_midi_generations[role] = generation
        if role == "send":
            self._remote_midi_status_label.setText(message)
            self._remote_midi_status_label.setToolTip(message)
            _apply_remote_status_palette(self._remote_midi_status_label, status_type)
            self._sync_side_rail()
            return
        self._remote_midi_peers = [
            {
                "id": str(peer.get("id", "")),
                "name": str(peer.get("name", "NativMix")),
                "host": str(peer.get("host", "")),
                "controller_name": str(peer.get("controller_name", "")),
            }
            for peer in peers
            if peer.get("id")
        ]
        self._populate_remote_midi_peers()
        _apply_remote_status_palette(self._remote_midi_status_label, status_type)
        self._remote_midi_status_label.setText(message)
        self._remote_midi_status_label.setToolTip(message)
        if " blocked:" in message:
            self._set_remote_sync_label("Mixer sync: Unavailable", message)
            _apply_remote_status_palette(self._remote_sync_status_label, "warning")
        self._set_remote_connect_action(bool(selected_peer_id))
        self._remote_midi_connect_btn.setProperty("active_peer_id", selected_peer_id)
        self._update_remote_midi_ui_state()
        self._sync_side_rail()

    @pyqtSlot(str, str)
    def apply_sleep_inhibitor_status(self, state: str, detail: str) -> None:
        """Display the authoritative platform inhibitor state."""
        labels = {
            "off": "Off",
            "acquiring": "Requesting",
            "active": "Active",
            "denied": "Denied",
            "unavailable": "Unavailable",
        }
        self._sleep_inhibitor_status_label.setText(f"Sleep prevention: {labels.get(state, state.title())}")
        self._sleep_inhibitor_status_label.setToolTip(detail)
        self._sync_side_rail()

    def _populate_remote_midi_peers(self) -> None:
        """Rebuild the friendly peer list without persisting volatile addresses."""
        selected_id = self._config.remote_midi_peer_id
        selected_name = self._config.remote_midi_peer_name
        peers = list(self._remote_midi_peers)
        if selected_id and not any(peer["id"] == selected_id for peer in peers):
            peers.append(
                {
                    "id": selected_id,
                    "name": selected_name or "Selected computer",
                    "host": "",
                    "controller_name": "",
                }
            )

        name_counts: dict[str, int] = {}
        for peer in peers:
            name_counts[peer["name"]] = name_counts.get(peer["name"], 0) + 1

        self._remote_midi_peer_box.blockSignals(True)
        self._remote_midi_peer_box.clear()
        if not peers:
            self._remote_midi_peer_box.addItem("No NativMix senders found", userData=None)
        for peer in peers:
            label = peer["name"]
            controller_name = peer.get("controller_name") or "Remote controller"
            label += f" - {controller_name}"
            if peer["host"]:
                label += f" ({peer['host']})"
            if name_counts[peer["name"]] > 1:
                label += f" [{peer['id'][:8]}]"
            if peer["id"] == selected_id and peer not in self._remote_midi_peers:
                label += " - Disconnected"
            self._remote_midi_peer_box.addItem(label, userData=dict(peer))
        index = next(
            (
                idx
                for idx in range(self._remote_midi_peer_box.count())
                if (self._remote_midi_peer_box.itemData(idx) or {}).get("id") == selected_id
            ),
            0,
        )
        self._remote_midi_peer_box.setCurrentIndex(index)
        self._remote_midi_peer_box.blockSignals(False)

    def _set_remote_connect_action(self, connected: bool) -> None:
        action = "Disconnect" if connected else "Connect"
        description = (
            "Disconnect the selected remote controller session."
            if connected
            else "Connect to the selected remote controller sender."
        )
        self._remote_midi_connect_btn.setText(action)
        self._remote_midi_connect_btn.setAccessibleName(f"{action} remote controller")
        self._remote_midi_connect_btn.setAccessibleDescription(description)
        self._remote_midi_connect_btn.setToolTip(description)

    def _set_remote_sync_label(self, text: str, detail: str = "") -> None:
        description = detail or text
        self._remote_sync_status_label.setText(text)
        self._remote_sync_status_label.setToolTip(description)
        self._remote_sync_status_label.setAccessibleDescription(description)

    def _update_hardware_ui_state(self) -> None:
        mode = self._config.input_mode
        self._midi_box.setEnabled(mode in ("hybrid", "midi_only"))
        self._port_box.setEnabled(mode in ("usb", "hybrid"))
        self._baud_box.setEnabled(mode in ("usb", "hybrid"))
        self._usb_port_row.setVisible(mode in ("usb", "hybrid"))
        self._midi_device_row.setVisible(mode in ("hybrid", "midi_only"))
        self._usb_status_label.setVisible(mode in ("usb", "hybrid"))
        self._midi_status_label.setVisible(mode in ("hybrid", "midi_only"))
        self._midi_fader_feedback_cb.blockSignals(True)
        self._midi_fader_feedback_cb.setChecked(self._config.midi_fader_feedback)
        self._midi_fader_feedback_cb.setEnabled(mode in ("hybrid", "midi_only"))
        self._midi_fader_feedback_cb.blockSignals(False)
        self._update_remote_midi_ui_state()

    def _update_remote_midi_ui_state(self) -> None:
        """Show only controls relevant to the selected remote role."""
        role = self._configured_remote_role()
        sending = self._config.remote_midi_send_enabled
        receiving = self._config.remote_midi_receive_enabled
        virtual_index = self._midi_box.findData("VIRTUAL_PORT")
        if virtual_index >= 0:
            model = self._midi_box.model()
            if isinstance(model, QStandardItemModel):
                virtual_item = model.item(virtual_index)
                virtual_enabled = getattr(self, "_midi_backend", None) == "rtmidi"
                if virtual_enabled:
                    virtual_item.setFlags(virtual_item.flags() | Qt.ItemFlag.ItemIsEnabled)
                    virtual_item.setToolTip("")
                else:
                    virtual_item.setFlags(virtual_item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
        self._remote_midi_mode_hint.setVisible(role != "off")
        self._remote_midi_send_row.setVisible(sending)
        self._remote_midi_receive_row.setVisible(receiving)
        self._remote_midi_name_edit.setEnabled(sending)
        self._allow_remote_mixer_editing_cb.setEnabled(receiving)
        permission_context = (
            " This persistent permission applies while this computer is in Receive role."
            if receiving
            else " Enable Receive to change this persistent permission."
        )
        self._allow_remote_mixer_editing_cb.setToolTip(
            "Allow the connected remote computer to view and edit this computer's mixer profiles.\n"
            + _REMOTE_TRUST_WARNING + permission_context
        )
        self._remote_midi_peer_box.setEnabled(receiving)
        self._remote_midi_refresh_btn.setEnabled(receiving)
        has_peer = self._remote_midi_peer_box.currentData() is not None
        active = bool(self._remote_midi_connect_btn.property("active_peer_id"))
        self._remote_midi_connect_btn.setEnabled(receiving and (has_peer or active))
        self._remote_sync_status_label.setVisible(role != "off")
        self._remote_receive_sync_status_label.setVisible(sending and receiving)
        self._remote_midi_status_label.setVisible(False)
        if role == "off":
            self._remote_midi_status_label.setText("Remote controller: Off")
            _apply_remote_status_palette(self._remote_midi_status_label, "disabled")
        elif sending:
            self._remote_midi_status_label.setText("Starting Remote Send; waiting for a remote computer...")
            _apply_remote_status_palette(self._remote_midi_status_label, "connecting")
        if (
            sending
            and self._remote_sync_state_generation < 0
        ):
            self._set_remote_sync_label("Mixer sync: Waiting for receiver")
        elif receiving and not self._config.allow_remote_mixer_editing:
            self._set_remote_sync_label("Mixer sync: Permission disabled")
        self._sync_side_rail()

    def set_remote_mixer_available(self, available: bool) -> None:
        self.remote_mixer_availability_changed.emit(available)

    @property
    def mixer_target(self) -> str:
        return self._mixer_target

    @property
    def remote_mixer_status(self) -> tuple[str, str]:
        return self._remote_mixer_status

    def select_mixer_target(self, target: str) -> None:
        """Select ``"local"`` or ``"remote"`` independently of connectivity."""
        if target not in ("local", "remote"):
            return
        self._preferred_mixer_target = target
        if self._gui_settings is not None:
            self._gui_settings.setValue("mixer/target", target)
        self._set_mixer_target(target)

    def _set_mixer_target(self, target: str) -> None:
        if target == self._mixer_target:
            return
        self._mixer_target = target
        self.mixer_target_changed.emit(target)

    @pyqtSlot(int, str, str)
    def apply_remote_receive_sync_status(self, generation: int, status: str, detail: str) -> None:
        if generation < self._remote_receive_sync_generation:
            return
        self._remote_receive_sync_generation = generation
        if status == "Connected":
            palette_status = "stable"
        elif status in {"Unavailable", "Reconnecting", "Syncing"}:
            palette_status = "connecting"
        else:
            palette_status = "warning"
        if status == "Unavailable":
            status = "Waiting for sender"
            detail = "Waiting for the sender's mixer connection."
        if not self._config.remote_midi_send_enabled:
            self._set_remote_sync_label(f"Mixer sync: {status}", detail)
            label = self._remote_sync_status_label
        else:
            label = self._remote_receive_sync_status_label
            label.setText(f"Receive mixer sync: {status}")
            label.setToolTip(detail)
            label.setAccessibleDescription(detail)
        _apply_remote_status_palette(label, palette_status)

    @pyqtSlot(int, str, str)
    def apply_remote_sync_status(self, generation: int, status: str, detail: str) -> None:
        """Apply a generation-tagged mixer sync status independently of MIDI."""
        if not self._config.remote_midi_send_enabled and self._config.remote_midi_receive_enabled:
            self.apply_remote_receive_sync_status(generation, status, detail)
            return
        if generation < self._remote_sync_state_generation:
            return
        self._remote_sync_state_generation = generation
        self._remote_mixer_status = (status, detail)
        self.remote_mixer_status_changed.emit(status, detail)
        if status == "Connected":
            palette_status = "stable"
        elif status in {"Reconnecting", "Syncing"}:
            palette_status = "connecting"
        else:
            palette_status = "warning"
        if status in {"Unavailable", "Reconnecting"} and self._preferred_mixer_target != "remote":
            status = "Waiting for receiver"
            detail = "Waiting for the receiver's mixer connection."
            palette_status = "connecting"
        self._set_remote_sync_label(f"Mixer sync: {status}", detail)
        _apply_remote_status_palette(self._remote_sync_status_label, palette_status)

    @pyqtSlot(int)
    def _on_input_mode_changed(self, index: int) -> None:
        modes = ["usb", "hybrid", "midi_only"]
        mode = modes[index] if 0 <= index < len(modes) else "usb"
        self._config.input_mode = mode
        self._config.save()
        self._update_hardware_ui_state()
        logger.debug("Input mode changed to: %s", mode)

    @pyqtSlot(int)
    def _on_midi_device_selected(self, index: int) -> None:
        device = self._midi_box.itemData(index)
        if device is not None:
            self._config.midi_device = normalize_midi_device_name(device)
            self._config.save()
            self._update_remote_midi_ui_state()
            logger.debug("MIDI device selected: %s", device)

    @pyqtSlot(bool)
    def _on_remote_midi_send_toggled(self, enabled: bool) -> None:
        self._config.remote_midi_send_enabled = enabled
        if not enabled:
            self.set_remote_mixer_available(False)
        self.remote_mixer_enabled_changed.emit(enabled)
        self._remote_settings_changed()

    @pyqtSlot(bool)
    def _on_remote_midi_receive_toggled(self, enabled: bool) -> None:
        self._config.remote_midi_receive_enabled = enabled
        self._remote_settings_changed()

    def _remote_settings_changed(self) -> None:
        self._config.save()
        self._remote_midi_state_generation = -1
        self._remote_sync_state_generation = -1
        self._remote_midi_generations = {"send": -1, "receive": -1}
        self._remote_receive_sync_generation = -1
        self._update_hardware_ui_state()
        logger.info("Remote MIDI capabilities changed to %s", self._configured_remote_role())

    @pyqtSlot(bool)
    def _on_remote_midi_connect_clicked(self, checked: bool = False) -> None:
        del checked
        if self._remote_midi_connect_btn.property("active_peer_id"):
            self._config.remote_midi_peer_id = ""
            self._config.remote_midi_peer_name = ""
            self._remote_midi_connect_btn.setProperty("active_peer_id", "")
            self._set_remote_connect_action(False)
        else:
            peer = self._remote_midi_peer_box.currentData()
            if not peer:
                logger.warning("Remote MIDI connect requested without a discovered peer")
                return
            self._config.remote_midi_peer_name = str(peer.get("name", ""))
            self._config.remote_midi_peer_id = str(peer.get("id", ""))
            self._remote_midi_connect_btn.setProperty("active_peer_id", self._config.remote_midi_peer_id)
            self._set_remote_connect_action(True)
        self._config.save()
        self._remote_midi_state_generation = -1
        self._update_remote_midi_ui_state()

    def _apply_remote_midi_name(self) -> None:
        name = self._remote_midi_name_edit.text()
        if name == self._config.remote_midi_name:
            return
        self._config.remote_midi_name = name
        self._config.save()
        self._remote_midi_name_edit.setText(self._config.remote_midi_name)

    @pyqtSlot(int)
    def _on_port_selected(self, index: int) -> None:
        # When selection changes from the dropdown, use the item data
        port = self._port_box.itemData(index)  # None = Auto
        # Convert None to empty string for consistency
        if port is None:
            self._port_box.setEditText("")
        else:
            self._port_box.setEditText(port)

    @pyqtSlot(str)
    def _on_port_text_changed(self, text: str) -> None:
        self._port_debounce_timer.start()

    @pyqtSlot()
    def _apply_port_text(self) -> None:
        port = self._port_box.currentText().strip() or None
        self._config.hardware_port = port
        self._config.save()
        self.port_changed.emit(port or "")
        logger.debug("Port applied: %s", port or "auto")

    @pyqtSlot(int)
    def _on_baud_rate_changed(self, index: int) -> None:
        rate = self._baud_box.itemData(index)
        if rate is not None:
            self._config.baud_rate = rate
            self._config.save()
            logger.debug("Baud rate changed to: %d", rate)

    @pyqtSlot(bool)
    def _on_debug_logging_toggled(self, checked: bool) -> None:
        self._config.debug_logging = checked
        self._config.save()
        if checked:
            logging.getLogger().setLevel(logging.DEBUG)
            logger.debug("Extensive Debug Logging enabled.")
        else:
            logging.getLogger().setLevel(logging.INFO)
            logger.debug("Extensive Debug Logging disabled.")

    @pyqtSlot(bool)
    @_slot_guard
    def _on_update_checks_toggled(self, checked: bool) -> None:
        self._config.check_for_updates = checked
        self._config.save()
        self.update_checks_changed.emit(checked)
        logger.debug("GitHub update checks %s", "enabled" if checked else "disabled")

    @pyqtSlot(int)
    def _on_routing_owner_changed(self, index: int) -> None:
        owner = self._routing_owner_box.itemData(index)
        if owner:
            self.set_routing_owner_status(owner, None, "Applying runtime selection")
            self._config.routing_owner = owner
            self._config.save()
            logger.debug("Routing owner changed to: %s", owner)

    @pyqtSlot(str, str, str)
    def set_routing_owner_status(
        self,
        preference: str,
        effective_owner: str | None,
        reason: str = "",
    ) -> None:
        """Show the saved preference separately from the runtime-effective owner."""
        labels = {
            "nativmix": "NativMix",
            "easyeffects": "Easy Effects",
            "none": "None",
            "auto": "Auto",
        }
        preference_label = labels.get(preference, preference)
        effective_label = labels.get(effective_owner, effective_owner or "Pending")
        self._routing_owner_badge.setText(
            f"Preference: {preference_label} | Effective: {effective_label}"
        )
        self._routing_owner_badge.setToolTip(reason)



    @pyqtSlot()
    def _open_log_folder(self) -> None:
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        from nativmix.utils.paths import get_log_dir

        log_dir = get_log_dir()
        if log_dir.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_dir)))
        else:
            logger.warning("Log directory does not exist yet: %s", log_dir)

    @pyqtSlot(int)
    def _on_master_selected(self, index: int) -> None:
        name = self._master_box.itemData(index)
        if name:
            self.master_output_changed.emit(name)
            logger.debug("Master output selected via GUI: %s", name)

    @pyqtSlot(bool)
    @_slot_guard
    def _on_autostart_toggled(self, checked: bool) -> None:
        message = ""
        if self._use_windows_autostart:
            ok = _enable_autostart_windows() if checked else _disable_autostart_windows()
            actual = _is_autostart_enabled_windows()
            _suffix = " (Registry)"
        elif self._use_portal_autostart:
            previous = self._config.portal_autostart_enabled
            self._autostart_btn.blockSignals(True)
            self._autostart_btn.setChecked(previous)
            self._autostart_btn.setText("Autostart: PENDING (Portal)")
            self._autostart_btn.setEnabled(False)
            self._autostart_btn.blockSignals(False)
            if not self._autostart_portal.request(checked):
                self._set_portal_autostart_button(previous)
            return
        elif self._use_systemd:
            ok = _enable_service() if checked else _disable_service()
            actual = _is_service_enabled()
            _suffix = " (systemd)"
        else:
            ok = _enable_autostart() if checked else _disable_autostart()
            actual = _is_autostart_enabled()
            _suffix = ""
        self._autostart_btn.blockSignals(True)
        self._autostart_btn.setChecked(actual)
        self._autostart_btn.setText(f"Autostart: {'ON' if actual else 'OFF'}{_suffix}")
        self._autostart_btn.blockSignals(False)
        if not ok:
            logger.warning(
                "Autostart toggle failed (windows=%s, flatpak=%s, systemd=%s): %s",
                self._use_windows_autostart,
                self._use_portal_autostart,
                self._use_systemd,
                message or "(no detail)",
            )
            QMessageBox.warning(
                self,
                "Autostart",
                message or "Could not change autostart. Check the log for details.",
            )

    @pyqtSlot(bool, bool, str)
    @_slot_guard
    def _on_portal_autostart_finished(self, requested: bool, success: bool, detail: str) -> None:
        if success:
            self._config.portal_autostart_enabled = requested
            self._config.save()
        else:
            logger.warning("Portal autostart was not changed: %s", detail)
        self._set_portal_autostart_button(self._config.portal_autostart_enabled)

    def _set_portal_autostart_button(self, enabled: bool) -> None:
        self._autostart_btn.blockSignals(True)
        self._autostart_btn.setChecked(enabled)
        self._autostart_btn.setText(f"Autostart: {'ON' if enabled else 'OFF'} (Portal)")
        self._autostart_btn.setEnabled(True)
        self._autostart_btn.blockSignals(False)

    @pyqtSlot(bool)
    def _on_transparency_toggled(self, checked: bool) -> None:
        self._config.transparency = checked
        self._config.save()
        logger.debug("Transparency toggled: %s", checked)

    def set_crossfader_enabled(self, enabled: bool, *, editable: bool = True) -> None:
        with QSignalBlocker(self._crossfader_cb):
            self._crossfader_cb.setChecked(enabled)
        self._crossfader_cb.setEnabled(editable)

    @_slot_guard
    @pyqtSlot(int)
    def _on_ui_theme_changed(self, _index: int) -> None:
        theme = self._ui_theme_box.currentData()
        if not isinstance(theme, str):
            return
        self._config.ui_theme = theme
        self._config.save()
        from PyQt6.QtWidgets import QApplication

        from nativmix.gui.theme import apply_ui_theme

        app = QApplication.instance()
        if app is not None:
            apply_ui_theme(app, theme)

    @pyqtSlot(bool)
    def _on_auto_search_toggled(self, checked: bool) -> None:
        self._config.auto_search_device = checked
        self._config.save()
        logger.debug("Auto-discover Device toggled: %s", checked)

    @pyqtSlot(bool)
    def _on_midi_fader_feedback_toggled(self, checked: bool) -> None:
        self._config.midi_fader_feedback = checked
        self._config.save()
        logger.debug("MIDI fader feedback toggled: %s", checked)

    @pyqtSlot(int)
    def _on_mixer_strips_per_row_changed(self, strips_per_row: int) -> None:
        if self._gui_settings is not None:
            self._gui_settings.setValue("mixer/strips_per_row", strips_per_row)
        self.mixer_strips_per_row_changed.emit(strips_per_row)

    @pyqtSlot(int)
    def _on_mixer_rows_changed(self, rows: int) -> None:
        if self._gui_settings is not None:
            self._gui_settings.setValue("mixer/rows", rows)
        self.mixer_rows_changed.emit(rows)

    @pyqtSlot(str)
    def _on_mixer_view_changed(self, view: str) -> None:
        if self._gui_settings is not None:
            self._gui_settings.setValue("mixer/view", view)
        self.mixer_view_changed.emit(view)

    @pyqtSlot(bool)
    def _on_show_mixer_colors_toggled(self, checked: bool) -> None:
        if self._gui_settings is not None:
            self._gui_settings.setValue("mixer/show_colors", checked)
        self.mixer_colors_changed.emit(checked)

    @pyqtSlot(bool)
    def _on_window_decorations_toggled(self, checked: bool) -> None:
        if self._gui_settings is not None:
            self._gui_settings.setValue("window/show_decorations", checked)
        self.window_decorations_changed.emit(checked)

    @pyqtSlot(bool)
    def _on_prevent_moving_toggled(self, checked: bool) -> None:
        self._prevent_moving_preference = checked
        if self._gui_settings is not None:
            self._gui_settings.setValue("window/prevent_moving", checked)
        self.prevent_moving_changed.emit(checked)

    @pyqtSlot(bool)
    def _on_prevent_resizing_toggled(self, checked: bool) -> None:
        self._prevent_resizing_preference = checked
        if self._gui_settings is not None:
            self._gui_settings.setValue("window/prevent_resizing", checked)
        self.prevent_resizing_changed.emit(checked)

    def set_prevent_moving_supported(self, supported: bool) -> None:
        self._prevent_moving_cb.setEnabled(supported)
        if supported:
            self._prevent_moving_cb.setToolTip("Prevent moving the window with the mouse.")
        else:
            self._prevent_moving_cb.setToolTip(
                "Preventing movement is unavailable with system decorations on this platform."
            )
        checked = supported and self._prevent_moving_preference
        if self._prevent_moving_cb.isChecked() != checked:
            with QSignalBlocker(self._prevent_moving_cb):
                self._prevent_moving_cb.setChecked(checked)
            self.prevent_moving_changed.emit(checked)

    def set_prevent_resizing_supported(self, supported: bool) -> None:
        self._prevent_resizing_cb.setEnabled(supported)
        if supported:
            self._prevent_resizing_cb.setToolTip("Keep the window at its current size.")
        else:
            self._prevent_resizing_cb.setToolTip("Turn off Compact to prevent resizing.")
        checked = supported and self._prevent_resizing_preference
        if self._prevent_resizing_cb.isChecked() != checked:
            with QSignalBlocker(self._prevent_resizing_cb):
                self._prevent_resizing_cb.setChecked(checked)
            self.prevent_resizing_changed.emit(checked)

    @pyqtSlot(bool)
    def _on_prevent_remote_sleep_toggled(self, checked: bool) -> None:
        self._config.prevent_remote_sleep = checked
        self._config.save()
        logger.info("Remote system sleep prevention %s", "enabled" if checked else "disabled")

    @pyqtSlot(bool)
    def _on_allow_remote_mixer_editing_toggled(self, checked: bool) -> None:
        self._config.allow_remote_mixer_editing = checked
        self._config.save()
        logger.info("Remote mixer editing permission %s", "enabled" if checked else "disabled")

    @pyqtSlot(int)
    def _on_curve_changed(self, slider_value: int) -> None:
        """Convert slider integer (100-300) to exponent (1.00-3.00) and persist."""
        exponent = slider_value / 100.0
        self._curve_value_label.setText(f"Value: {exponent:.2f}")
        self._config.set_volume_exponent(exponent)
        self._config.save()
        logger.debug("Volume curve exponent updated to: %.2f", exponent)

    @_slot_guard
    @pyqtSlot(bool)
    def _on_restore_fader_toggled(self, checked: bool = False) -> None:
        if self._mixer is None:
            return
        active_id = self._mixer.active_profile_id
        if not active_id:
            return
        try:
            self._mixer.set_profile_restore_fader_positions(active_id, checked)
        except Exception:
            logger.exception("Error saving restore_fader_positions")
        if self._mixer.is_remote:
            profile = self._mixer.load_profile(active_id)
            self._restore_fader_cb.blockSignals(True)
            self._restore_fader_cb.setChecked(bool(profile.get("restore_fader_positions", False)))
            self._restore_fader_cb.blockSignals(False)
        else:
            self.restore_fader_positions_changed.emit(checked)

    @_slot_guard
    @pyqtSlot(bool)
    def _on_delete_profile_clicked(self, checked: bool = False) -> None:
        if self._mixer is None:
            return
        active_id = self._mixer.active_profile_id
        if not active_id:
            return
        if len(self._mixer.list_profiles()) <= 1:
            logger.debug("Delete profile ignored — only one profile exists")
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

    def _start_profile_cc_learn(self, target: str) -> None:
        """Start MIDI-learn for a profile CC. target: 'next', 'prev', 'direct'."""
        self.profile_cc_learning = True
        self._profile_next_learn_btn.setText("Cancel" if target == "next" else "Learn")
        self._profile_prev_learn_btn.setText("Cancel" if target == "prev" else "Learn")
        self._profile_direct_learn_btn.setText("Cancel" if target == "direct" else "Learn")
        self.profile_cc_learn_started.emit(target)

    def _clear_profile_cc(self, target: str) -> None:
        remote_direct = bool(target == "direct" and self._mixer and self._mixer.is_remote)
        if target == "next":
            self._config.profile_midi_next_cc = None
            self._profile_next_cc_label.setText("—")
        elif target == "prev":
            self._config.profile_midi_prev_cc = None
            self._profile_prev_cc_label.setText("—")
        elif target == "direct" and self._mixer:
            active_id = self._mixer.active_profile_id
            if active_id:
                try:
                    self._mixer.set_profile_midi_switch_cc(active_id, None)
                    remote_direct = self._mixer.is_remote
                    if remote_direct:
                        profile = self._mixer.load_profile(active_id)
                        cc = profile.get("midi_switch_cc")
                        self._profile_direct_cc_label.setText(f"CC {cc}" if cc is not None else "—")
                    else:
                        self._profile_direct_cc_label.setText("—")
                except Exception:
                    logger.exception("Error clearing direct profile CC")
        if not remote_direct:
            self._config.save()
            self._config.settings_changed.emit()

    def set_mixer_facade(self, mixer_facade: Any) -> None:
        """Switch only receiver-owned profile controls to a new facade."""
        old_mixer = self._mixer
        if old_mixer is not None:
            try:
                old_mixer.pending_changed.disconnect(self._on_mixer_pending_changed)
            except (AttributeError, RuntimeError, TypeError):
                pass
        self._mixer = mixer_facade
        remote = bool(getattr(mixer_facade, "is_remote", False))
        mixer_facade.pending_changed.connect(self._on_mixer_pending_changed)
        self._on_mixer_pending_changed("profile:restore", False)
        self._on_mixer_pending_changed("profile:direct-midi", False)
        self._on_mixer_pending_changed("profiles", False)
        if hasattr(self, "_save_profile_btn"):
            self._save_profile_btn.setEnabled(not remote)
            self._save_profile_btn.setToolTip(
                "Receiver edits are committed immediately after canonical acknowledgement."
                if remote
                else "Save current channel assignments to the active profile."
            )
        for widget in (
            getattr(self, "_profile_next_learn_btn", None),
            getattr(self, "_profile_prev_learn_btn", None),
            getattr(self, "_profile_next_clear_btn", None),
            getattr(self, "_profile_prev_clear_btn", None),
        ):
            if widget is not None:
                widget.setEnabled(not remote)
                if remote:
                    widget.setToolTip("Next/previous profile CC is machine-local and is not synchronized.")
        if self.active_media_button is not None:
            self.active_media_button.setEnabled(not remote)
            if remote:
                self.active_media_button.cancel_learn()
                self.active_media_button.setToolTip("Configure media bindings on the receiving computer.")
        local_audio_tooltip = (
            "This affects this computer's audio. Leave remote mixer control before changing it."
        )
        for widget, local_tooltip in (
            (getattr(self, "_master_box", None), "Select system default audio output."),
            (getattr(self, "_master_refresh_btn", None), "Refresh outputs."),
            (
                getattr(self, "_panic_btn", None),
                "Evacuate all apps to default output, destroy V-Sinks, reset UI mapping.",
            ),
        ):
            if widget is not None:
                widget.setEnabled(not remote)
                widget.setToolTip(local_audio_tooltip if remote else local_tooltip)
        self._sync_side_rail()

    @pyqtSlot(str, bool)
    def _on_mixer_pending_changed(self, control_key: str, pending: bool) -> None:
        editable = bool(
            self._mixer
            and (
                not self._mixer.is_remote
                or self._mixer.editing_allowed
            )
        )
        controls = {
            "profile:restore": (self._restore_fader_cb,),
            "profile:direct-midi": (
                self._profile_direct_learn_btn,
                self._profile_direct_clear_btn,
            ),
            "profiles": (self._delete_profile_btn,),
        }
        for control in controls.get(control_key, ()):
            control.setEnabled(editable and not pending)

    # ── Public profile UI API ─────────────────────────────────────────────

    def update_profile_ui(self, profile: dict, can_delete: bool) -> None:
        """Update the Profile section widgets from a profile dict."""
        cb = self._restore_fader_cb
        cb.blockSignals(True)
        cb.setChecked(profile.get("restore_fader_positions", False))
        cb.blockSignals(False)
        cc = profile.get("midi_switch_cc")
        self._profile_direct_cc_label.setText(f"CC {cc}" if cc is not None else "—")
        pending = bool(self._mixer and self._mixer.is_pending("profiles"))
        editable = bool(
            self._mixer
            and (
                not self._mixer.is_remote
                or self._mixer.editing_allowed
            )
        )
        self._delete_profile_btn.setEnabled(editable and can_delete and not pending)

    def update_profile_midi_ccs(self, next_cc: int | None, prev_cc: int | None) -> None:
        """Update the global profile MIDI CC labels."""
        self._profile_next_cc_label.setText(f"CC {next_cc}" if next_cc is not None else "—")
        self._profile_prev_cc_label.setText(f"CC {prev_cc}" if prev_cc is not None else "—")

    def reset_cc_learn_buttons(self) -> None:
        """Reset all profile CC Learn buttons to their default text."""
        self.profile_cc_learning = False
        self._profile_next_learn_btn.setText("Learn")
        self._profile_prev_learn_btn.setText("Learn")
        self._profile_direct_learn_btn.setText("Learn")
