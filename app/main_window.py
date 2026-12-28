import math
import os
import random
import datetime
from PyQt5.QtCore import Qt, QTimer, QEvent, QObject, QPointF, QRectF
from PyQt5.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QPolygonF
from PyQt5.QtWidgets import (
    QWidget, QLabel, QMessageBox, QApplication, QSystemTrayIcon,
    QVBoxLayout, QHBoxLayout, QPushButton,
)

from app.config.constants import (
    ICON_FILE, IMAGE_DIRECTORY, WINDOW_SIZE_WIDTH, WINDOW_SIZE_HEIGHT
)
from app.config.manager import config_manager
from app.services import (
    time_service, system_service, update_service, keyboard_service, feedback_service,
)
from app.ui import (
    TrayMenu,
    SettingsDialog,
    CustomTimerDialog,
    ReminderDialog,
    CustomAsciiHelpDialog,
    ascii_art,
    ascii_aquarium,
)
from app.utils.image import transparent_pixmap
from app.utils.logger import logger


# 全局输入反馈专用 Qt 事件类型（用于 Hook 线程 → GUI 线程投递）
INPUT_FEEDBACK_EVENT_TYPE = QEvent.registerEventType()

# 手动检查更新结果事件（后台检查线程 → GUI 线程投递）
MANUAL_UPDATE_CHECK_EVENT_TYPE = QEvent.registerEventType()

# 下班前多少分钟开始显示秒数倒计时文本（刻度格始终显示，文本只是补充）
COUNTDOWN_TEXT_MINUTES = 5


class InputFeedbackEvent(QEvent):
    """携带按键气泡文本（已渲染成键帽 ASCII）的自定义事件。"""

    def __init__(self, text):
        super().__init__(INPUT_FEEDBACK_EVENT_TYPE)
        self.text = text


class ManualUpdateCheckEvent(QEvent):
    """手动检查更新的结果事件。latest_version 为 None 表示检查失败。"""

    def __init__(self, has_update, latest_version, current_version):
        super().__init__(MANUAL_UPDATE_CHECK_EVENT_TYPE)
        self.has_update = has_update
        self.latest_version = latest_version
        self.current_version = current_version


class WorkProgressIndicator(QWidget):
    """底部工作进度指示：多种纯图形样式，每小时随机换一种。

    所有样式共用同一份进度（0-100），只是换成不同的隐喻：刻度格、咖啡液面、
    蜡烛高度、植物长势、沙漏、台阶小人。整点随机切换样式，避免长期盯同一种
    产生审美疲劳；进度颜色统一，最后 10 分钟转为橙红。
    """

    STYLES = ('grid', 'coffee', 'candle', 'plant', 'hourglass', 'stairs')
    WIDTH = 78
    HEIGHT = 40
    URGENT_MINUTES = 10
    ANIMATION_INTERVAL_MS = 200

    # 柔和的灰蓝：纯黑在浅色桌面上太重，压过宠物本身
    FILLED_COLOR = QColor(122, 128, 138, 205)
    EMPTY_COLOR = QColor(122, 128, 138, 60)
    OUTLINE_COLOR = QColor(122, 128, 138, 120)
    URGENT_COLOR = QColor(226, 116, 100, 220)
    FLAME_COLOR = QColor(226, 116, 100, 220)

    # 刻度格样式参数
    CELL_COLUMNS = 6
    CELL_COUNT = 12
    CELL_SIZE = 10
    CELL_GAP = 3

    def __init__(self, parent=None):
        super().__init__(parent)
        # 不拦截鼠标：点击穿透到主窗口，拖动窗口与右键菜单行为保持不变
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFixedSize(self.WIDTH, self.HEIGHT)
        self._progress = 0.0
        self._urgent = False
        self._phase = 0
        self._style = random.choice(self.STYLES)
        self._hour_key = self._current_hour_key()
        self._painters = {
            'grid': self._paint_grid,
            'coffee': self._paint_coffee,
            'candle': self._paint_candle,
            'plant': self._paint_plant,
            'hourglass': self._paint_hourglass,
            'stairs': self._paint_stairs,
        }
        logger.info(f"Progress indicator style: {self._style}")
        # 火苗抖动、沙子下落、小人起伏这些小动画靠它推进
        self._animation_timer = QTimer(self)
        self._animation_timer.timeout.connect(self._advance_animation)
        self._animation_timer.start(self.ANIMATION_INTERVAL_MS)

    @staticmethod
    def _current_hour_key():
        return int(datetime.datetime.now().timestamp() // 3600)

    def set_state(self, progress, urgent=False):
        """progress 为 0-100 的完成百分比。"""
        self._progress = max(0.0, min(100.0, progress))
        self._urgent = urgent
        self._switch_style_if_hour_changed()
        self.update()

    # ── 样式轮换与动画 ─────────────────────────────────────

    def _switch_style_if_hour_changed(self):
        hour_key = self._current_hour_key()
        if hour_key == self._hour_key:
            return
        self._hour_key = hour_key
        previous = self._style
        self._style = random.choice([s for s in self.STYLES if s != previous])
        logger.info(f"Progress indicator style switched: {previous} -> {self._style}")

    def _advance_animation(self):
        self._phase = (self._phase + 1) % 600
        self.update()

    # ── 绘制 ──────────────────────────────────────────────

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, False)
        color = self.URGENT_COLOR if self._urgent else self.FILLED_COLOR
        self._painters[self._style](painter, color)
        painter.end()

    def _fill_shape(self, painter, color, points):
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)
        painter.drawPolygon(QPolygonF([QPointF(x, y) for x, y in points]))

    def _stroke(self, painter, color, points, width=1.4):
        painter.setPen(QPen(color, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.setBrush(Qt.NoBrush)
        painter.drawPolyline(QPolygonF([QPointF(x, y) for x, y in points]))

    def _fill_ellipse(self, painter, color, cx, cy, rx, ry):
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QRectF(cx - rx, cy - ry, rx * 2, ry * 2))

    def _paint_grid(self, painter, color):
        rows = (self.CELL_COUNT + self.CELL_COLUMNS - 1) // self.CELL_COLUMNS
        grid_width = self.CELL_COLUMNS * self.CELL_SIZE + (self.CELL_COLUMNS - 1) * self.CELL_GAP
        grid_height = rows * self.CELL_SIZE + (rows - 1) * self.CELL_GAP
        left = (self.WIDTH - grid_width) // 2
        top = (self.HEIGHT - grid_height) // 2
        cells = self._progress / 100 * self.CELL_COUNT
        full_cells = int(cells)
        partial_px = int(round((cells - full_cells) * self.CELL_SIZE))
        for index in range(self.CELL_COUNT):
            row, column = divmod(index, self.CELL_COLUMNS)
            x = left + column * (self.CELL_SIZE + self.CELL_GAP)
            y = top + row * (self.CELL_SIZE + self.CELL_GAP)
            painter.fillRect(x, y, self.CELL_SIZE, self.CELL_SIZE, self.EMPTY_COLOR)
            if index < full_cells:
                painter.fillRect(x, y, self.CELL_SIZE, self.CELL_SIZE, color)
            elif index == full_cells and partial_px > 0:
                # 当前这一格按进度从左往右填，保留格内的连续过渡
                painter.fillRect(x, y, partial_px, self.CELL_SIZE, color)

    def _paint_coffee(self, painter, color):
        """咖啡液面：液面高度 = 剩余。"""
        # 杯身（上宽下窄）与把手
        self._stroke(painter, self.OUTLINE_COLOR,
                     [(24, 15), (25, 30), (27, 34), (49, 34), (51, 30), (52, 15)], 1.4)
        painter.setPen(QPen(self.OUTLINE_COLOR, 1.4, Qt.SolidLine, Qt.RoundCap))
        painter.setBrush(Qt.NoBrush)
        painter.drawArc(QRectF(50, 18, 10, 11), -70 * 16, 140 * 16)

        # 液面按剩余比例从杯底往上长
        remaining = 1 - self._progress / 100
        inner_bottom = 32
        inner_height = 14
        liquid_height = max(1.0, remaining * inner_height)
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)
        painter.drawRect(QRectF(27, inner_bottom - liquid_height, 22, liquid_height))

        # 热气：随相位轻微上下浮动
        steam_alpha = 70 + int(50 * math.sin(self._phase * 0.25))
        steam_color = QColor(122, 128, 138, max(30, steam_alpha))
        for index, x in enumerate((31, 39, 47)):
            offset = math.sin(self._phase * 0.3 + index) * 1.2
            self._stroke(painter, steam_color, [(x, 13 + offset), (x, 7 + offset)], 1.2)

    def _paint_candle(self, painter, color):
        """蜡烛：烛身长度 = 剩余，火苗会轻微抖动。"""
        base_y = 36
        remaining = 1 - self._progress / 100
        body_height = 6 + remaining * 22
        body_top = base_y - body_height
        self._stroke(painter, self.OUTLINE_COLOR, [(29, base_y), (49, base_y)], 1.4)
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)
        painter.drawRect(QRectF(34, body_top, 10, body_height))
        self._stroke(painter, self.OUTLINE_COLOR, [(39, body_top), (39, body_top - 3)], 1.2)

        flicker = math.sin(self._phase * 0.5)
        self._fill_ellipse(painter, self.FLAME_COLOR,
                           39, body_top - 7 + flicker * 0.6, 2.6, 4.4 + flicker * 0.5)

    def _paint_plant(self, painter, color):
        """植物：从土里长出来的高度 = 进度，末段开花。"""
        self._fill_shape(painter, self.EMPTY_COLOR, [(32, 30), (46, 30), (44, 36), (34, 36)])
        sway = math.sin(self._phase * 0.2) * 0.8
        growth = self._progress / 100
        stem_top_y = 30 - growth * 24
        self._stroke(painter, color, [(39, 30), (39 + sway, stem_top_y)], 2.0)

        if growth >= 0.35:
            leaf_y = 30 - growth * 15
            self._fill_ellipse(painter, color, 35 + sway, leaf_y, 3.6, 2.0)
        if growth >= 0.65:
            leaf_y = 30 - growth * 19
            self._fill_ellipse(painter, color, 43 + sway, leaf_y, 3.6, 2.0)
        if growth >= 0.85:
            self._fill_ellipse(painter, self.FLAME_COLOR, 39 + sway, stem_top_y - 1.5, 2.4, 2.4)

    def _paint_hourglass(self, painter, color):
        """沙漏：上瓶沙量 = 剩余，下瓶沙量 = 已过。"""
        self._stroke(painter, self.OUTLINE_COLOR, [(28, 5), (50, 5)], 1.6)
        self._stroke(painter, self.OUTLINE_COLOR, [(28, 35), (50, 35)], 1.6)
        # 上下两个三角分别画，避免一条折线在颈部连成 Z 字
        self._stroke(painter, self.OUTLINE_COLOR, [(28, 7), (50, 7), (39, 20), (28, 7)], 1.2)
        self._stroke(painter, self.OUTLINE_COLOR, [(28, 33), (50, 33), (39, 20), (28, 33)], 1.2)

        remaining = 1 - self._progress / 100
        self._fill_shape(painter, color, [(28, 7), (50, 7), (39, 7 + 12 * remaining)])
        self._fill_shape(painter, color,
                         [(28, 33), (50, 33), (39, 33 - 12 * self._progress / 100)])

        # 颈部落沙：三个点循环下落
        for index in range(3):
            y = 20 + ((self._phase * 0.6 + index * 4) % 12)
            self._fill_ellipse(painter, color, 39, y, 0.9, 0.9)

    def _paint_stairs(self, painter, color):
        """台阶：整条梯子对应一整天，小人位置 = 进度。"""
        self._stroke(painter, self.OUTLINE_COLOR,
                     [(18, 36), (28, 36), (28, 31), (38, 31), (38, 26), (48, 26),
                      (48, 21), (58, 21), (58, 16), (68, 16)], 1.3)
        fraction = self._progress / 100
        x = 18 + fraction * 50
        y = 36 - fraction * 20 - abs(math.sin(self._phase * 0.3)) * 0.8
        self._fill_ellipse(painter, color, x, y, 2.6, 2.6)



class _DragFilter(QObject):
    """让鼠标落在子控件（图片 / ASCII 标签）上也能拖动整个窗口。

    ASCII 模式里 ascii_label 几乎铺满窗口，QLabel 在富文本（rainbow 场景）
    下会吞掉鼠标事件，导致按下后 MainWindow 收不到 press/move，拖不动。
    事件过滤器拦截左键按下/移动/释放，直接移动顶层窗口；右键菜单走独立的
    ContextMenu 事件，不受影响。
    """

    def __init__(self, window):
        super().__init__(window)
        self._window = window
        self._drag_offset = None

    def eventFilter(self, obj, event):
        etype = event.type()
        if etype == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
            self._drag_offset = event.globalPos() - self._window.pos()
            return True
        if etype == QEvent.MouseMove and event.buttons() & Qt.LeftButton and self._drag_offset is not None:
            self._window.move(event.globalPos() - self._drag_offset)
            return True
        if etype == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
            self._drag_offset = None
            return True
        return False


class MainWindow(QWidget):
    def __init__(self, app):
        super().__init__()
        self.app = app
        logger.debug("MainWindow.__init__ start")
        self._setup_ui()
        self._setup_tray_menu()
        self._setup_timers()
        self._setup_keyboard_hook()
        self._sync_input_feedback()
        system_service.sync_run_on_startup()
        self._schedule_auto_update_check()
        logger.info("MainWindow initialization complete")

    def _setup_ui(self):
        logger.debug("Setting up UI components")
        self.setFocusPolicy(Qt.StrongFocus)

        # 图片模式：随机轮换图片
        self.countdown_label = QLabel(self)
        self.countdown_label.setAlignment(Qt.AlignCenter)
        self.countdown_label.setStyleSheet("background: transparent;")
        self.countdown_label.setContextMenuPolicy(Qt.CustomContextMenu)
        self.countdown_label.customContextMenuRequested.connect(self.show_context_menu)

        # ASCII 模式：字符动画
        # 字号越小 → 单个字符格子越小 → 同一块动画区域内能容纳更多字符，
        # 也就是动画“分辨率”越高（配合 ascii_art 里加粗的 2x 网格帧）。
        self.ascii_label = QLabel(self)
        self.ascii_label.setFont(QFont("Consolas", 6))
        self.ascii_label.setAlignment(Qt.AlignCenter)
        self.ascii_label.setWordWrap(False)
        self.ascii_label.setTextFormat(Qt.PlainText)
        self.ascii_label.setStyleSheet("background: transparent; color: #000000;")
        self.ascii_label.setContextMenuPolicy(Qt.CustomContextMenu)
        self.ascii_label.customContextMenuRequested.connect(self.show_context_menu)

        self.display_timer = QTimer(self)
        self.display_timer.timeout.connect(self.update_timer_display)
        self.display_timer.start(100)
        logger.debug("Display timer started (100ms interval)")

        self.time_label = QLabel('', self)
        self.time_label.setAlignment(Qt.AlignCenter)
        self.time_label.setStyleSheet("background: transparent; color: #000000; font-size: 10px; font-weight: bold;")

        # 工作进度指示：常驻底部的纯图形进度，样式每小时随机轮换
        self.work_start_time = None
        self.progress_indicator = WorkProgressIndicator(self)

        # 动画文件名标签：常驻底部小字，仅 ASCII 模式显示当前播放的动画文件名
        self.filename_label = QLabel('', self)
        self.filename_label.setAlignment(Qt.AlignCenter)
        self.filename_label.setStyleSheet("background: transparent; color: #666666; font-size: 8px;")
        self.filename_label.hide()

        # 按键/鼠标反馈气泡：独立浮层，不参与布局，只在有输入事件时临时显示，
        # 这样出现/消失都不会挤压或移动宠物动画。
        self.feedback_label = QLabel(self)
        self.feedback_label.setFont(QFont("Consolas", 9))
        self.feedback_label.setAlignment(Qt.AlignCenter)
        self.feedback_label.setWordWrap(False)
        self.feedback_label.setTextFormat(Qt.PlainText)
        # 无底片无边框：直接以黑色文字显示按键名，与宠物 ASCII 同为透明背景 + 黑色
        self.feedback_label.setStyleSheet("background: transparent; color: #000000;")
        self.feedback_label.hide()
        # 气泡不拦截鼠标事件：点击仍透传给下层宠物标签（走 _DragFilter 拖动）
        self.feedback_label.setAttribute(Qt.WA_TransparentForMouseEvents)

        # ASCII/图片标签铺满或占用窗口时，按下拖动事件会被 QLabel 吞掉，
        # 用事件过滤器统一接管拖动，保证两种显示模式都能拖动位置。
        self._drag_filter = _DragFilter(self)
        for _label in (self.countdown_label, self.ascii_label, self.time_label, self.filename_label):
            _label.installEventFilter(self._drag_filter)

        # 提醒动作按钮栏：上下班提醒时浮在宠物动画底部（不进布局，避免挤压动画）。
        # 下班弹窗不再提供关机按钮，动作统一放这里。
        self._pet_action_bar = QWidget(self)
        pet_bar_layout = QHBoxLayout(self._pet_action_bar)
        pet_bar_layout.setContentsMargins(0, 0, 0, 0)
        pet_bar_layout.setSpacing(4)
        self._pet_confirm_btn = self._make_pet_action_button(
            "确认已打卡", self._on_pet_confirm_checked_in)
        self._pet_shutdown_btn = self._make_pet_action_button(
            "关机", self._on_pet_shutdown)
        pet_bar_layout.addWidget(self._pet_confirm_btn)
        pet_bar_layout.addWidget(self._pet_shutdown_btn)
        self._pet_action_bar.hide()
        self._active_reminder_dialog = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 4)
        layout.setSpacing(2)
        layout.addWidget(self.countdown_label, 1, Qt.AlignCenter)
        layout.addWidget(self.ascii_label, 1)
        # 水平居中固定：adjustSize() 让 label 宽度随文本变宽变窄，
        # 若不做水平居中，文本中心点会左右漂移（倒计时跳来跳去）。
        layout.addWidget(self.time_label, 0, Qt.AlignHCenter)
        layout.addWidget(self.progress_indicator, 0, Qt.AlignHCenter)
        layout.addWidget(self.filename_label, 0, Qt.AlignHCenter)

        self.setParent(None)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint)
        screen_rect = QApplication.primaryScreen().availableGeometry()
        x = screen_rect.right() - WINDOW_SIZE_WIDTH - 10
        y = screen_rect.top() + 10
        self.setGeometry(x, y, WINDOW_SIZE_WIDTH, WINDOW_SIZE_HEIGHT)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.show()
        logger.debug(f"Window positioned at ({x}, {y}), size=({WINDOW_SIZE_WIDTH}x{WINDOW_SIZE_HEIGHT})")

        self._setup_ascii_animation()

    def _setup_timers(self):
        current_time = datetime.datetime.now()
        is_first_start = time_service.is_first_start_of_day()
        logger.info(f"Timer setup | now={current_time.strftime('%H:%M:%S')} | is_first_start={is_first_start}")

        if is_first_start:
            time_service.write_start_time(current_time)

        is_flexible = config_manager.is_flexible
        work_start_time, work_end_time, job_record_time = time_service.calculate_work_end_time(
            start_time=current_time, is_flexible=is_flexible
        )

        self.work_start_time = work_start_time
        self.timer_expiry = work_end_time
        logger.info(f"Timer setup: now={current_time.strftime('%H:%M')}, "
                     f"flexible={is_flexible}, work_end={work_end_time.strftime('%H:%M')}")

        checkout_enabled = config_manager.get_reminder_setting('checkout_reminder')
        if checkout_enabled:
            delay = time_service.calculate_remaining_seconds(work_end_time)
            self.timer_type = delay
            logger.info(f"Checkout reminder enabled, delay={delay:.0f}s "
                        f"({delay/60:.1f}min)")
            self.reminder_timer = QTimer(self)
            self.reminder_timer.timeout.connect(self.show_checkout_reminder)
            self.reminder_timer.setSingleShot(True)
            self.reminder_timer.start(int(delay * 1000))
        else:
            logger.info("Checkout reminder is DISABLED in settings")

        job_record_enabled = config_manager.get_reminder_setting('job_record_reminder')
        if job_record_enabled:
            delay2 = time_service.calculate_remaining_seconds(job_record_time)
            self.reminder_timer2 = QTimer(self)
            self.reminder_timer2.timeout.connect(self.show_job_record_warning)
            self.reminder_timer2.setSingleShot(True)
            self.reminder_timer2.start(int(delay2 * 1000))

        if is_first_start and config_manager.get_reminder_setting('checkin_reminder'):
            # 推迟到事件循环启动后弹出：打卡提醒已改为非模态，不再阻塞初始化；
            # 延迟到主窗口显示完成后再弹出体验更好。
            QTimer.singleShot(0, self.show_checkin_reminder)

    def _setup_tray_menu(self):
        logger.debug("Setting up tray menu")
        self.tray_menu = TrayMenu(ICON_FILE, self)
        self.tray_menu.open_action.triggered.connect(self.move_to_front)
        self.tray_menu.custom_timer_action.triggered.connect(self.show_custom_timer_dialog)
        self.tray_menu.custom_ascii_action.triggered.connect(self.show_custom_ascii_help)
        self.tray_menu.reload_animations_action.triggered.connect(self.reload_ascii_animations)
        self.tray_menu.settings_action.triggered.connect(self.show_settings_dialog)
        self.tray_menu.check_updates_action.triggered.connect(self.check_updates_manually)
        self.tray_menu.exit_action.triggered.connect(self.exit_app)
        self.tray_menu.tray_icon.activated.connect(self.on_tray_icon_activated)
        self._manual_checking = False

    def _setup_keyboard_hook(self):
        logger.debug("Setting up keyboard hook")
        keyboard_service.set_enter_key_callback(self.toggle_qq_window)
        keyboard_service.start_listening()

    # ── 输入反馈（按键/鼠标气泡）───────────────────────────

    def _sync_input_feedback(self):
        """按配置开关/重连全局输入 Hook（启动时与设置页保存后都会调用）。"""
        if config_manager.show_input_feedback:
            if not feedback_service.is_started:
                logger.info("Enabling key/mouse feedback hooks")
                feedback_service.start(
                    on_key=self._on_global_key,
                    on_mouse=self._on_global_mouse)
        elif feedback_service.is_started:
            logger.info("Disabling key/mouse feedback hooks")
            feedback_service.stop()
            self._hide_feedback()

    def _on_global_key(self, key_name):
        """键盘 Hook 线程回调：转成显示文本后投递到 GUI 线程。"""
        try:
            text = ascii_art.key_display_label(key_name)
        except Exception as e:
            logger.debug(f"Ignored feedback key {key_name!r}: {e}")
            return
        QApplication.postEvent(self, InputFeedbackEvent(text))

    def _on_global_mouse(self, button):
        """鼠标 Hook 线程回调：转成显示文本后投递到 GUI 线程。"""
        try:
            text = ascii_art.mouse_display_label(button)
        except Exception as e:
            logger.debug(f"Ignored feedback mouse {button!r}: {e}")
            return
        QApplication.postEvent(self, InputFeedbackEvent(text))

    def _show_feedback(self, text):
        """在宠物窗口上方显示按键气泡；每次输入都会刷新 1s 的消失计时。"""
        if not config_manager.show_input_feedback:
            return
        label = getattr(self, 'feedback_label', None)
        if label is None or not text:
            return
        label.setText(text)
        label.adjustSize()
        label.move(max(2, (self.width() - label.width()) // 2), 2)
        label.show()
        label.raise_()
        if not getattr(self, '_feedback_hide_timer', None):
            self._feedback_hide_timer = QTimer(self)
            self._feedback_hide_timer.setSingleShot(True)
            self._feedback_hide_timer.timeout.connect(self._hide_feedback)
        self._feedback_hide_timer.start(1000)

    def _hide_feedback(self):
        label = getattr(self, 'feedback_label', None)
        if label is not None:
            label.hide()

    def _schedule_auto_update_check(self):
        """根据配置延迟调度自动更新检测"""
        if not config_manager.should_auto_check():
            logger.info("Auto update check is disabled or deferred, skipping")
            return
        delay_ms = config_manager.check_update_delay * 1000
        logger.info(f"Scheduling auto update check in {config_manager.check_update_delay}s")
        QTimer.singleShot(delay_ms, self._check_for_updates)

    def _check_for_updates(self):
        import threading
        update_thread = threading.Thread(target=self._do_check_updates, daemon=True)
        update_thread.start()

    def _do_check_updates(self):
        logger.debug("Checking for updates in background thread")
        try:
            has_update, latest_version, current_version = update_service.check_for_updates()
            logger.info(f"Update check result: has_update={has_update}, latest={latest_version}, current={current_version}")
            if has_update:
                QApplication.postEvent(self, QEvent(QEvent.User))
        except Exception as e:
            logger.error(f"Error checking for updates: {e}", exc_info=True)

    def check_updates_manually(self):
        """托盘菜单手动触发更新检查：与自动检查不同，任何结果都反馈给用户。"""
        if self._manual_checking:
            logger.debug("Manual update check already in progress, ignoring")
            return
        self._manual_checking = True
        logger.info("Manual update check triggered from tray menu")
        self.tray_menu.show_message("MiniTools", "Checking for updates...")
        import threading
        threading.Thread(target=self._do_manual_check_updates, daemon=True).start()

    def _do_manual_check_updates(self):
        try:
            has_update, latest_version, current_version = update_service.check_for_updates()
            logger.info(f"Manual update check result: has_update={has_update}, "
                        f"latest={latest_version}, current={current_version}")
            QApplication.postEvent(
                self, ManualUpdateCheckEvent(has_update, latest_version, current_version))
        except Exception as e:
            logger.error(f"Error in manual update check: {e}", exc_info=True)
            QApplication.postEvent(self, ManualUpdateCheckEvent(False, None, None))

    def _on_manual_check_done(self, event):
        self._manual_checking = False
        if event.has_update:
            self._show_update_available_dialog()
        elif event.latest_version:
            self.tray_menu.show_message(
                "MiniTools", f"Already up to date (v{event.latest_version}).")
        else:
            self.tray_menu.show_message(
                "MiniTools", "Failed to check for updates. Please try again later.",
                QSystemTrayIcon.Warning)

    def _show_update_available_dialog(self):
        ReminderDialog.show_update_available(
            parent=self,
            on_update=self._on_update_now,
            on_defer=self._on_defer_update,
            on_disable=self._on_disable_update,
        )

    def update_timer_display(self):
        remaining_seconds = self._update_work_progress()

        custom_timer_seconds = 0
        if hasattr(self, 'custom_timer') and self.custom_timer and self.custom_timer.isActive():
            custom_timer_seconds = self.custom_timer.remainingTime() / 1000.0

        # 下班倒计时平时只看刻度格；最后 5 分钟额外补上秒数，和改动前一致
        parts = []
        if remaining_seconds is not None and 0 < remaining_seconds <= COUNTDOWN_TEXT_MINUTES * 60:
            parts.append('⏳ {:.0f}s'.format(remaining_seconds))
        if custom_timer_seconds > 0:
            minutes, seconds = divmod(int(custom_timer_seconds), 60)
            parts.append('⏱ {}:{:02d}'.format(minutes, seconds))
        display_text = '  '.join(parts)
        if display_text != self.time_label.text():
            self.time_label.setText(display_text)
            self.time_label.adjustSize()
        # 空标签直接隐藏，避免在宠物和刻度格之间留一条空白
        self.time_label.setVisible(bool(display_text))

        # 每 60s 重新掷一次显示模式：一半概率图片 / 一半概率 ASCII 动画
        now = datetime.datetime.now()
        if getattr(self, '_last_mode_roll', None) is None:
            self._last_mode_roll = now
        elif (now - self._last_mode_roll).total_seconds() > 60:
            self._last_mode_roll = now
            self._roll_mode()

        # 按应用状态刷新 ASCII 场景（待机 / 自定义计时→时钟）
        self._refresh_ascii_scene()

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.show()

    def _update_work_progress(self):
        """按当日实际时间刷新底部进度指示（不依赖下班提醒是否开启）。

        原先的秒数取自 reminder_timer，一旦关闭「下班提醒」该定时器不存在，
        显示就永远停在 0；这里改用 work_start_time / timer_expiry 自己算。
        返回距离下班还剩的秒数，时间点未知时返回 None。
        """
        if self.work_start_time is None or self.timer_expiry is None:
            return None
        now = datetime.datetime.now()
        total_seconds = (self.timer_expiry - self.work_start_time).total_seconds()
        if total_seconds <= 0:
            return None
        progress = (now - self.work_start_time).total_seconds() / total_seconds * 100
        progress = max(0.0, min(100.0, progress))
        remaining_seconds = (self.timer_expiry - now).total_seconds()
        urgent = 0 < remaining_seconds <= WorkProgressIndicator.URGENT_MINUTES * 60
        self.progress_indicator.set_state(progress, urgent)
        return remaining_seconds

    # ── ASCII 动画播放器 ───────────────────────────────────

    def _setup_ascii_animation(self):
        """初始化显示：随机选待机场景 + 掷一次显示模式（一半图片/一半 ASCII）。"""
        # 动画全部来自外部文件，可能一个都没加载到（文件夹被删/损坏）
        self._idle_scene = (
            random.choice(ascii_art.IDLE_SCENES) if ascii_art.IDLE_SCENES else None)
        self._scene_name = None
        self._frame_index = 0

        # 鱼缸（动态场景）：抽中后接管显示到 _aquarium_until 为止
        self._aquarium_until = None
        self._aquarium_scene = None

        self._ascii_timer = QTimer(self)
        self._ascii_timer.timeout.connect(self._advance_ascii_frame)

        self._scene_timer = QTimer(self)
        self._scene_timer.timeout.connect(self._switch_idle_scene)
        self._scene_timer.start(20000)

        # 启动时掷一次显示模式：一半概率随机图片，一半概率 ASCII 动画
        self._display_mode = random.choice(['image', 'ascii'])
        logger.info(f"Display mode rolled: {self._display_mode}")
        self._apply_mode()

    def _switch_idle_scene(self):
        """每 20s 换一个待机形象（场景来自内置默认与用户自定义动画）。"""
        if ascii_art.IDLE_SCENES:
            self._idle_scene = random.choice(ascii_art.IDLE_SCENES)

    def reload_ascii_animations(self):
        """托盘触发：重新扫描 ascii_animations/ 目录，并立刻切换新动画展示。"""
        loaded = ascii_art.load_external_scenes()
        if not ascii_art.IDLE_SCENES:
            logger.warning("No ascii scenes available after reload")
            return
        # 当前场景可能已随外部文件删除而消失，重置后再决策
        if self._scene_of(self._scene_name) is None:
            self._scene_name = None
        # 正停在待机场景上时换一个新场景，让重载效果立刻可见；
        # 时钟/鱼缸场景保持不动，避免打断正在进行的状态
        if self._scene_name == self._idle_scene:
            self._idle_scene = random.choice(ascii_art.IDLE_SCENES)
        self._display_mode = 'ascii'
        self._apply_mode()
        self._refresh_ascii_scene()
        logger.info("Reloaded ascii animations (external: %s)", len(loaded))

    def _advance_ascii_frame(self):
        scene = self._scene_of(self._scene_name)
        if scene is None:
            return
        tank = scene.get("_tank")
        row_colors = None
        if tank is None:
            self._frame_index = (self._frame_index + 1) % len(scene["frames"])
            frame = None
        else:
            # 鱼缸：没有固定帧序列，每帧按鱼的当前状态现算；
            # 每条鱼颜色不同，按行着色（一鱼一行）
            frame = tank.next_frame()
            row_colors = tank.row_colors()
        self.ascii_label.setText(
            ascii_art.render_frame(scene, self._frame_index, frame, row_colors))

    def _scene_of(self, name):
        """按场景名取场景字典：鱼缸是动态场景，其余来自 ascii_art.SCENES。"""
        if name == ascii_aquarium.AQUARIUM_SCENE_NAME:
            return self._aquarium_scene
        return ascii_art.SCENES.get(name)

    def _set_scene(self, name):
        """切换场景并重置播放（fps/颜色/文本格式跟着场景走）。"""
        scene = self._scene_of(name)
        if scene is None:
            # 场景可能随文件被删而消失（默认动画也来自外部文件），回退到待机场景
            name = self._idle_scene
            scene = self._scene_of(name)
        if name is None or name == self._scene_name:
            return
        self._scene_name = name
        self._frame_index = 0
        self.filename_label.setText(scene.get("_filename", name))
        if scene.get("rainbow"):
            self.ascii_label.setTextFormat(Qt.RichText)
            self.ascii_label.setStyleSheet("background: transparent;")
        else:
            self.ascii_label.setTextFormat(Qt.PlainText)
            self.ascii_label.setStyleSheet(
                "background: transparent; color: {};".format(scene["color"]))
        self._ascii_timer.setInterval(int(1000 / scene["fps"]))
        self._ascii_timer.start()
        self._advance_ascii_frame()

    def _ensure_ascii_running(self):
        """确保 ASCII 播放器在跑（从图片模式切回来时定时器可能已停）。"""
        if self._scene_name is None:
            self._set_scene(self._decide_scene())
        elif not self._ascii_timer.isActive():
            scene = self._scene_of(self._scene_name)
            if scene is None:
                return
            self._ascii_timer.setInterval(int(1000 / scene["fps"]))
            self._ascii_timer.start()
            self._advance_ascii_frame()

    def _apply_mode(self):
        """按当前 _display_mode 显示：随机图片 或 ASCII 动画，二选一。"""
        if self._display_mode == 'ascii':
            self.ascii_label.show()
            self.filename_label.show()
            self.countdown_label.hide()
            self._ensure_ascii_running()
        else:
            self.countdown_label.show()
            self.ascii_label.hide()
            self.filename_label.hide()
            self._ascii_timer.stop()
            self._pick_random_image()
        # 显示模式切换后宠物区域尺寸变了，按钮栏跟着重新贴合
        if self._pet_action_bar.isVisible():
            self._position_pet_action_bar()

    def _roll_mode(self):
        """每 60s 重新掷一次显示模式：小概率进鱼缸，否则一半图片 / 一半 ASCII。"""
        if self._aquarium_active():
            # 鱼缸播放中：不重掷，让它播满 3 分钟
            return
        if random.random() < ascii_aquarium.AQUARIUM_CHANCE:
            self._start_aquarium()
            return
        self._display_mode = random.choice(['image', 'ascii'])
        logger.info(f"Display mode re-rolled: {self._display_mode}")
        self._apply_mode()

    def _aquarium_active(self):
        """鱼缸是否仍在播放期内；过期则顺手清掉标记，回到常规场景判定。"""
        if self._aquarium_until is None:
            return False
        if datetime.datetime.now() >= self._aquarium_until:
            self._aquarium_until = None
            logger.info("Aquarium finished")
            return False
        return True

    def _aquarium_grid(self):
        """按 ascii_label 的实际尺寸与 Consolas 字符宽高，算出鱼缸的字符网格。"""
        metrics = QFontMetrics(self.ascii_label.font())
        char_w = max(1, metrics.horizontalAdvance("M"))
        char_h = max(1, metrics.height())
        return (max(8, (self.ascii_label.width() - 2) // char_w),
                max(3, (self.ascii_label.height() - 2) // char_h))

    def _start_aquarium(self):
        """抽中鱼缸：按宠物窗口的字符容量新建一缸随机游动的鱼并接管显示。"""
        # 隐藏的控件不会被布局分配空间：图片模式下直接量 ascii_label 会读到
        # 偏小的旧高度，鱼缸会被压扁。先切到 ASCII 并刷新布局，再量尺寸。
        self._display_mode = 'ascii'
        self.countdown_label.hide()
        self.ascii_label.show()
        self.filename_label.show()
        self.layout().activate()
        cols, rows = self._aquarium_grid()
        self._aquarium_scene = ascii_aquarium.build_scene(
            ascii_aquarium.FishTank(cols, rows))
        self._aquarium_until = datetime.datetime.now() + datetime.timedelta(
            seconds=ascii_aquarium.AQUARIUM_DURATION)
        # 清空当前场景名，强制 _apply_mode 重新挂载动态场景
        self._scene_name = None
        logger.info(f"Aquarium started: grid={cols}x{rows}, "
                    f"fish={len(self._aquarium_scene['_tank'].fish)}, "
                    f"duration={ascii_aquarium.AQUARIUM_DURATION}s")
        self._apply_mode()

    def _pick_random_image(self):
        """从 images/timers/ 随机选一张图显示（保留原有随机换图逻辑）。"""
        try:
            image_files = [
                f for f in os.listdir(IMAGE_DIRECTORY)
                if f.lower().endswith(('.png', '.jpg', '.jpeg'))
            ]
        except OSError as e:
            logger.error(f"Failed to list image directory: {e}")
            image_files = []
        if not image_files:
            logger.warning("No pet images found, falling back to ASCII animation")
            self._display_mode = 'ascii'
            self._apply_mode()
            return
        image_path = os.path.join(IMAGE_DIRECTORY, random.choice(image_files))
        pixmap = transparent_pixmap(image_path).scaled(
            60, 60, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.countdown_label.setPixmap(pixmap)
        logger.debug(f"Picked pet image: {os.path.basename(image_path)}")

    def _refresh_ascii_scene(self):
        """按应用状态决定目标场景并切换（每 100ms 刷新，切场景很廉价）。

        仅 ASCII 模式生效；图片模式下不动动画（等 _roll_mode 掷回来）。
        """
        if not hasattr(self, '_display_mode') or self._display_mode != 'ascii':
            return
        target = self._decide_scene()
        self._set_scene(target)

    def _decide_scene(self):
        # 鱼缸优先：抽中后 3 分钟内接管显示
        if self._aquarium_active():
            return ascii_aquarium.AQUARIUM_SCENE_NAME
        custom = getattr(self, 'custom_timer', None)
        if custom is not None and custom.isActive():
            return 'clock'
        return self._idle_scene

    # ── 提醒动作按钮栏（浮在宠物动画底部）───────────────

    @staticmethod
    def _make_pet_action_button(text, on_click):
        btn = QPushButton(text)
        btn.setCursor(Qt.PointingHandCursor)
        # 不抢焦点：点按钮不会打断全局快捷键/输入反馈
        btn.setFocusPolicy(Qt.NoFocus)
        btn.setStyleSheet(
            "QPushButton { background: rgba(255,255,255,0.88); color: #222222;"
            "  border: 1px solid #bbbbbb; border-radius: 3px;"
            "  padding: 2px 6px; font-size: 9px; }"
            "QPushButton:hover { background: #ffffff; }"
            "QPushButton:pressed { background: #e4e4e4; }"
        )
        btn.clicked.connect(on_click)
        return btn

    def _position_pet_action_bar(self):
        """把按钮栏居中贴到当前宠物显示区域（ASCII 动画或图片）的底部。"""
        bar = self._pet_action_bar
        # 提醒可能在窗口首次显示时立刻触发，先强制布局一次拿到真实几何
        self.layout().activate()
        bar.adjustSize()
        anchor = self.ascii_label if self.ascii_label.isVisible() else self.countdown_label
        x = anchor.x() + (anchor.width() - bar.width()) // 2
        y = anchor.y() + anchor.height() - bar.height() - 2
        bar.move(max(2, x), max(2, y))

    def _show_pet_actions(self, allow_shutdown):
        """显示按钮栏：上班提醒只有「确认已打卡」，下班提醒额外带「关机」。"""
        self._pet_shutdown_btn.setVisible(allow_shutdown)
        self._position_pet_action_bar()
        self._pet_action_bar.show()
        self._pet_action_bar.raise_()

    def _hide_pet_actions(self):
        self._pet_action_bar.hide()

    def _begin_pet_actions(self, dialog, allow_shutdown):
        """提醒弹出时挂上按钮；用户关掉弹窗后按钮栏自动收起。"""
        self._active_reminder_dialog = dialog
        self._show_pet_actions(allow_shutdown)
        if dialog is not None:
            dialog.finished.connect(
                lambda *_: self._on_reminder_dialog_closed(dialog))

    def _on_reminder_dialog_closed(self, dialog):
        if self._active_reminder_dialog is dialog:
            self._active_reminder_dialog = None
            self._hide_pet_actions()

    def _on_pet_confirm_checked_in(self):
        logger.info("Check-in/check-out acknowledged from pet action bar")
        dialog = self._active_reminder_dialog
        self._hide_pet_actions()
        if dialog is not None:
            dialog.close()

    def _on_pet_shutdown(self):
        logger.warning("Shutdown requested from pet action bar")
        self._hide_pet_actions()
        self.shutdown_computer()

    def show_checkin_reminder(self):
        logger.info("Showing check-in reminder dialog")
        dialog = ReminderDialog.show_checkin(self)
        self._begin_pet_actions(dialog, allow_shutdown=False)

    def show_job_record_warning(self):
        logger.info("Showing job record reminder dialog")
        ReminderDialog.show_job_record(self)

    def show_checkout_reminder(self):
        logger.info("Checkout reminder triggered!")
        is_flexible = config_manager.is_flexible
        logger.info(f"Checkout reminder: is_flexible={is_flexible}")
        dialog = ReminderDialog.show_checkout(self, is_flexible)
        self._begin_pet_actions(dialog, allow_shutdown=True)

    def show_custom_timer_dialog(self):
        logger.debug("Opening custom timer dialog (non-modal)")
        dialog = CustomTimerDialog(self)
        dialog.timer_started.connect(self.start_custom_countdown)
        dialog.show_centered()

    def show_custom_ascii_help(self):
        """托盘 Custom Animations...：弹出使用说明（不改功能，只讲清用法）。"""
        logger.debug("Opening custom ascii help dialog (non-modal)")
        dialog = CustomAsciiHelpDialog(self)
        dialog.show_centered()

    def show_settings_dialog(self):
        logger.debug("Opening settings dialog (non-modal)")
        dialog = SettingsDialog(
            self,
            update_callback=self.update_application,
            apply_callback=self._sync_input_feedback,
        )
        dialog.show()
        logger.debug("Settings dialog shown")

    def start_custom_countdown(self, minutes, message=""):
        logger.info(f"Starting custom countdown: {minutes} minutes, message: {message!r}")
        if hasattr(self, 'custom_timer'):
            self.custom_timer.stop()
            logger.debug("Stopped previous custom timer")

        self.custom_timer_message = message
        self.custom_timer = QTimer(self)
        self.custom_timer.timeout.connect(self.show_custom_timer_reminder)
        self.custom_timer.setSingleShot(True)
        self.custom_timer.start(minutes * 60 * 1000)

    def show_custom_timer_reminder(self):
        logger.info("Custom timer expired, showing reminder")
        message = getattr(self, 'custom_timer_message', '')
        ReminderDialog.show_custom_timer(self, message)

    def update_application(self):
        from PyQt5.QtWidgets import QDialog, QVBoxLayout, QLabel, QProgressBar, QPushButton

        local_exe_path = update_service.get_local_exe_path()

        progress_dialog = QDialog(self)
        progress_dialog.setWindowTitle("Downloading Update")
        progress_dialog.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.Dialog)
        progress_dialog.setModal(False)
        progress_dialog.resize(300, 120)

        layout = QVBoxLayout()
        label = QLabel("Downloading update...")
        layout.addWidget(label)

        progress_bar = QProgressBar()
        progress_bar.setRange(0, 100)
        layout.addWidget(progress_bar)

        cancel_button = QPushButton("Cancel")
        layout.addWidget(cancel_button)

        progress_dialog.setLayout(layout)
        progress_dialog.show()
        QApplication.processEvents()

        download_cancelled = False

        def cancel_download():
            nonlocal download_cancelled
            download_cancelled = True

        cancel_button.clicked.connect(cancel_download)

        download_success = False
        download_error = None
        temp_exe_path = None

        def download_file():
            nonlocal download_success, download_error, temp_exe_path
            result = update_service.download_update(
                progress_callback=lambda progress, text: self._update_progress(progress_bar, label, progress, text)
            )
            download_success, temp_exe_path, download_error = result

        import threading
        download_thread = threading.Thread(target=download_file, daemon=True)
        download_thread.start()

        status_check_timer = QTimer(self)

        def check_download_status():
            if not download_thread.is_alive():
                status_check_timer.stop()
                progress_dialog.close()

                if download_cancelled:
                    QMessageBox.information(self, "Update Cancelled", "The update download was cancelled.")
                elif download_error:
                    QMessageBox.critical(self, "Update Failed", download_error)
                elif not download_success:
                    QMessageBox.critical(self, "Update Failed", "Download failed for unknown reason.")
                else:
                    self._complete_update(temp_exe_path, local_exe_path)

        status_check_timer.timeout.connect(check_download_status)
        status_check_timer.start(100)

    def _update_progress(self, progress_bar, label, progress, text):
        if progress is not None:
            progress_bar.setRange(0, 100)
            progress_bar.setValue(progress)
        else:
            progress_bar.setRange(0, 0)
        if text:
            label.setText(text)
        QApplication.processEvents()

    def _complete_update(self, temp_exe_path, local_exe_path):
        """生成 updater.bat 替换 exe 并重启（taskkill → 替换 → 拉起）。"""
        updater_script = update_service.prepare_updater_script(temp_exe_path, local_exe_path)
        if updater_script:
            update_service.run_updater(updater_script)
            self.exit_app()
        else:
            QMessageBox.critical(self, "Error", "Failed to prepare updater script.")

    def toggle_qq_window(self):
        logger.debug("Toggle QQ window triggered (Enter key)")
        system_service.toggle_qq_window()

    def shutdown_computer(self):
        logger.warning("Shutdown computer requested!")
        system_service.shutdown_computer()

    def move_to_front(self):
        logger.debug("Move window to front")
        self.show()
        self.raise_()
        self.activateWindow()

    def exit_app(self):
        logger.info("Exiting application")
        feedback_service.stop()
        keyboard_service.stop_listening()
        self.app.quit()

    def closeEvent(self, event):
        event.ignore()

    def on_tray_icon_activated(self, reason):
        logger.debug(f"Tray icon activated: reason={reason}")
        if reason == QSystemTrayIcon.Trigger:
            self.move_to_front()

    def show_context_menu(self, position):
        if not hasattr(self, 'tray_menu'):
            logger.warning("Context menu requested before tray menu is initialized")
            return
        self.tray_menu.menu.exec_(self.sender().mapToGlobal(position))

    def mousePressEvent(self, event):
        self.offset = event.pos()

    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.LeftButton:
            self.move(event.globalPos() - self.offset)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Return or event.key() == Qt.Key_Enter:
            self.toggle_qq_window()

    def event(self, event):
        if event.type() == INPUT_FEEDBACK_EVENT_TYPE:
            self._show_feedback(event.text)
            return True
        if event.type() == QEvent.User:
            logger.info("Update available event received, showing non-modal dialog")
            self._show_update_available_dialog()
            return True
        if event.type() == MANUAL_UPDATE_CHECK_EVENT_TYPE:
            self._on_manual_check_done(event)
            return True
        return super().event(event)

    def _on_update_now(self):
        """用户选择立即更新"""
        logger.info("User chose: update now")
        config_manager.clear_defer()
        self.update_application()

    def _on_defer_update(self):
        """用户选择下次提醒，7 天内不再自动检测"""
        logger.info("User chose: defer update")
        config_manager.defer_update()

    def _on_disable_update(self):
        """用户选择不再提示，关闭自动检测"""
        logger.info("User chose: disable auto update")
        config_manager.auto_check_update = False