import sys
import os
import json
import subprocess
import signal
from decimal import Decimal, ROUND_HALF_UP
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QTabWidget, QLabel,
    QLineEdit, QPushButton, QCheckBox, QFormLayout,
    QMessageBox, QTableWidget, QTableWidgetItem, QHeaderView,
    QScrollArea, QGroupBox, QSpinBox, QDoubleSpinBox, QApplication, QComboBox,
    QRadioButton, QButtonGroup, QTabBar
)
from PyQt5.QtCore import Qt, QSize
from PyQt5.QtGui import QFont, QIcon
from ui import styles
from ui.window_title import LargeTitleBar
from ota.core import save_config
from init.ppe import clothes_gate_mode
from setting.build_config import (
    CLOTHES_THRESHOLD_FIELDS, RECOGNITION_FILTERS, clothes_thresholds, face_width_percentages, recognition_filters,
)

# 設定檔路徑
CONFIG_PATH = os.path.join(os.path.dirname(
    os.path.dirname(__file__)), "config.json")

FIELD_FONT_SIZE = 15
BUTTON_FONT_SIZE = 16
WINDOW_TARGET_SIZE = QSize(1280, 860)
WINDOW_SCREEN_RATIO = 0.92

# 全域狀態旗標，供 setting_tool.py 的 Watchdog 讀取
IS_RESTARTING = False


class FullWidthTabBar(QTabBar):
    def tabSizeHint(self, index):
        size = super().tabSizeHint(index)
        parent = self.parentWidget()
        if parent and self.count() > 0:
            size.setWidth(max(size.width(), parent.width() // self.count()))
        return size


class FaceWidthInput(QLineEdit):
    def __init__(self):
        super().__init__()
        self._raw = ""
        self.textEdited.connect(self._remember)

    def _remember(self, text):
        self._raw = text

    def _show_percentage(self):
        try:
            number = self.value()
        except ValueError:
            return
        if 0 < number <= 100:
            display = Decimal(str(number)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
            self.setText(f"{display} %")

    def setValue(self, value):
        self._raw = str(value)
        self.setText(self._raw)
        if not self.hasFocus():
            self._show_percentage()

    def value(self):
        try:
            return float(self._raw)
        except ValueError:
            raise ValueError("請輸入有效的臉寬百分比。") from None

    def focusInEvent(self, event):
        self.setText(self._raw)
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._show_percentage()


class ConfigWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("系統參數設定")
        self.setWindowFlags(self.windowFlags() | Qt.FramelessWindowHint)
        self.setFont(QFont("Microsoft JhengHei", FIELD_FONT_SIZE))
        self._resize_for_site_display()
        self.config_data = {}

        # UI 初始化
        self.init_ui()

        # 載入設定
        self.load_config()

    def init_ui(self):
        outer_layout = QVBoxLayout()
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.setSpacing(0)
        self.setLayout(outer_layout)

        self.title_bar = LargeTitleBar(
            "系統參數設定", self, show_close=True, theme=self._saved_theme())
        outer_layout.addWidget(self.title_bar)

        content = QWidget()
        outer_layout.addWidget(content, 1)

        # 主佈局
        main_layout = QVBoxLayout()
        main_layout.setContentsMargins(24, 20, 24, 20)
        main_layout.setSpacing(16)
        content.setLayout(main_layout)
        content.setStyleSheet("""
            QLabel, QCheckBox, QRadioButton, QLineEdit, QSpinBox,
            QDoubleSpinBox, QComboBox, QTableWidget {
                font-size: 15pt;
            }
            QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
                min-height: 44px;
                padding: 8px 10px;
            }
            QLabel, QCheckBox, QRadioButton {
                font-weight: 600;
            }
            QCheckBox, QRadioButton {
                min-height: 38px;
                spacing: 12px;
            }
            QCheckBox::indicator {
                width: 26px;
                height: 26px;
                border: 3px solid #f5f5f5;
                border-radius: 5px;
                background-color: #1f2937;
            }
            QCheckBox::indicator:hover {
                border-color: #22d3ee;
            }
            QCheckBox::indicator:checked {
                background-color: #22c55e;
                border-color: #ffffff;
            }
            QRadioButton::indicator {
                width: 26px;
                height: 26px;
                border: 3px solid #f5f5f5;
                border-radius: 13px;
                background-color: #1f2937;
            }
            QRadioButton::indicator:hover {
                border-color: #22d3ee;
            }
            QRadioButton::indicator:checked {
                background-color: #22c55e;
                border-color: #ffffff;
            }
            QTabBar {
                qproperty-expanding: true;
                qproperty-usesScrollButtons: false;
                qproperty-elideMode: 0;
            }
            QTabBar::tab {
                font-size: 15pt;
                font-weight: 500;
                min-height: 38px;
                padding: 12px 10px;
            }
            QTabBar::tab:selected {
                font-weight: 700;
            }
            QGroupBox {
                font-size: 15pt;
                margin-top: 28px;
                padding: 18px 12px 12px 12px;
            }
            QPushButton {
                font-size: 16pt;
                min-height: 46px;
                padding: 8px 20px;
            }
            QHeaderView::section {
                font-size: 15pt;
                min-height: 38px;
                padding: 8px;
            }
        """)

        # 頁籤容器
        self.tabs = QTabWidget()
        self.tabs.setTabBar(FullWidthTabBar(self.tabs))
        self.tabs.setFont(QFont("Microsoft JhengHei", FIELD_FONT_SIZE))
        self.tabs.tabBar().setExpanding(True)
        self.tabs.tabBar().setUsesScrollButtons(False)
        self.tabs.tabBar().setElideMode(Qt.ElideNone)
        main_layout.addWidget(self.tabs)

        # 初始化各分頁
        self.tab_basic = QWidget()
        self.tab_server = QWidget()
        self.tab_recognition = QWidget()
        self.tab_schedule = QWidget()
        self.tab_voice = QWidget()
        self.tab_network = QWidget()

        self.tabs.addTab(self.tab_basic, "一般設定")
        self.tabs.addTab(self.tab_server, "伺服器")
        self.tabs.addTab(self.tab_recognition, "辨識參數")
        self.tabs.addTab(self.tab_schedule, "排程")
        self.tabs.addTab(self.tab_voice, "語音")
        self.tabs.addTab(self.tab_network, "網路/進階")

        # 構建各頁面內容
        self.init_tab_basic()
        self.init_tab_server()
        self.init_tab_recognition()
        self.init_tab_schedule()
        self.init_tab_voice()
        self.init_tab_network()

        # 底部按鈕區
        btn_layout = QHBoxLayout()
        self.btn_save = QPushButton("儲存設定")
        self.btn_save.setFixedHeight(62)
        self.btn_save.setFont(QFont("Microsoft JhengHei", BUTTON_FONT_SIZE, QFont.Bold))
        self.btn_save.setStyleSheet(
            "background-color: #4CAF50; color: white; border-radius: 5px;")
        self.btn_save.clicked.connect(self.save_config)

        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setFixedHeight(62)
        self.btn_cancel.setFont(QFont("Microsoft JhengHei", BUTTON_FONT_SIZE))
        self.btn_cancel.clicked.connect(self.close)

        btn_layout.addStretch(1)
        btn_layout.addWidget(self.btn_cancel)
        btn_layout.addWidget(self.btn_save)
        main_layout.addLayout(btn_layout)

    def _saved_theme(self):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f).get("theme", "dark")
        except Exception:
            return "dark"

    def _resize_for_site_display(self):
        width = WINDOW_TARGET_SIZE.width()
        height = WINDOW_TARGET_SIZE.height()
        screen = QApplication.primaryScreen()
        if screen:
            available = screen.availableGeometry()
            width = min(width, int(available.width() * WINDOW_SCREEN_RATIO))
            height = min(height, int(available.height() * WINDOW_SCREEN_RATIO))

        self.resize(width, height)
        self.setMinimumSize(min(width, 1050), min(height, 720))

    def create_form_group(self, title):
        group = QGroupBox(title)
        group.setFont(QFont("Microsoft JhengHei", FIELD_FONT_SIZE, QFont.Bold))
        layout = QFormLayout()
        layout.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        layout.setHorizontalSpacing(22)
        layout.setVerticalSpacing(14)
        group.setLayout(layout)
        return group, layout

    def init_tab_basic(self):
        # 使用滾動區域以支援更多內容
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        
        container = QWidget()
        layout = QVBoxLayout()
        container.setLayout(layout)
        scroll_area.setWidget(container)
        
        self.tab_basic.setLayout(QVBoxLayout())
        self.tab_basic.layout().addWidget(scroll_area)

        # 攝影機設定
        group_cam, form_cam = self.create_form_group("攝影機 RTSP 串流")
        self.in_camera_edit = QLineEdit()
        self.out_camera_edit = QLineEdit()
        form_cam.addRow("入口攝影機:", self.in_camera_edit)
        form_cam.addRow("出口攝影機:", self.out_camera_edit)
        layout.addWidget(group_cam)

        # (解析度現在由 Qt 自動偵測，不再需要手動輸入)

        # 介面風格
        group_ui, form_ui = self.create_form_group("介面風格")
        self.combo_theme = QComboBox()
        self.combo_theme.addItems(["暗色", "亮色"])
        # Connect change event to preview theme (optional, maybe safe)
        # self.combo_theme.currentIndexChanged.connect(self.preview_theme)
        form_ui.addRow("主題:", self.combo_theme)
        layout.addWidget(group_ui)

        group_hazard, form_hazard = self.create_form_group("危害告知單提醒")
        self.chk_hazard_notice = QCheckBox("啟用危害告知單簽署檢查")
        self.hazard_notice_seconds = QSpinBox()
        self.hazard_notice_seconds.setRange(1, 30)
        self.hazard_notice_seconds.setSuffix(" 秒")
        self.chk_hazard_notice.toggled.connect(self.hazard_notice_seconds.setEnabled)
        form_hazard.addRow(self.chk_hazard_notice)
        form_hazard.addRow("提醒顯示時間：", self.hazard_notice_seconds)
        hazard_hint = QLabel("未簽署時顯示「請先填寫工區危害告知單」\n時間到自動消失，切換人員時立即清除。")
        hazard_hint.setWordWrap(True)
        form_hazard.addRow(hazard_hint)
        layout.addWidget(group_hazard)

        # 功能開關
        group_feat, form_feat = self.create_form_group("功能開關")
        self.chk_clothes = QCheckBox("啟用服裝/安全帽偵測")
        self.clothes_gate_mode = QComboBox()
        self.clothes_gate_mode.addItem("安全帽＋反光背心", "helmet_and_vest")
        self.clothes_gate_mode.addItem("只需安全帽", "helmet_only")
        self.chk_clothes.toggled.connect(self.clothes_gate_mode.setEnabled)
        self.chk_clothes_show = QCheckBox("顯示服裝偵測框")
        self.chk_long_distance = QCheckBox("啟用遠距服裝辨識")
        self.clothes_gate_hold_seconds = QDoubleSpinBox()
        self.clothes_gate_hold_seconds.setRange(0.5, 10.0)
        self.clothes_gate_hold_seconds.setDecimals(1)
        self.clothes_gate_hold_seconds.setSingleStep(0.5)
        self.chk_qrcode = QCheckBox(
            "啟用 QR 碼掃描")  # [2026-02-04 Feature]
        self.chk_full_screen = QCheckBox("全螢幕模式")
        self.chk_auto_open = QCheckBox("開機自動啟動")

        form_feat.addRow(self.chk_clothes)
        form_feat.addRow("服裝通過條件：", self.clothes_gate_mode)
        self.clothes_threshold_inputs = {}
        for key, (label, _, minimum, maximum, step) in CLOTHES_THRESHOLD_FIELDS.items():
            if step == 1:
                field = QSpinBox()
                field.setSuffix(" 幀")
            else:
                field = QDoubleSpinBox()
                field.setDecimals(2)
            field.setRange(minimum, maximum)
            field.setSingleStep(step)
            form_feat.addRow(label, field)
            self.clothes_threshold_inputs[key] = field
        form_feat.addRow(self.chk_clothes_show)
        form_feat.addRow(self.chk_long_distance)
        form_feat.addRow("服裝通過有效時間 (秒):", self.clothes_gate_hold_seconds)
        form_feat.addRow(self.chk_qrcode)
        form_feat.addRow(self.chk_full_screen)
        form_feat.addRow(self.chk_auto_open)
        layout.addWidget(group_feat)
        layout.addStretch(1)

    def init_tab_server(self):
        layout = QVBoxLayout()
        self.tab_server.setLayout(layout)

        group, form = self.create_form_group("API 伺服器設定")

        self.srv_ip = QLineEdit()
        self.srv_user = QLineEdit()
        # 注意：config.json 中沒有 password 欄位? set_form.py 有用到，需確認 json
        self.srv_pass = QLineEdit()
        # 檢查 config.json 結構，Server 區塊有 password 嗎？ 之前的 read output 沒有看到。
        # 假設沒有 password，先保留欄位但可能不讀寫，或者如果 json 沒有就不存。

        self.srv_api_url = QLineEdit()
        self.srv_loc_id = QSpinBox()
        self.srv_loc_id.setRange(0, 999999)
        self.srv_face_dir = QLineEdit()

        form.addRow("伺服器 IP 位址:", self.srv_ip)
        form.addRow("使用者名稱:", self.srv_user)
        # form.addRow("密碼 (Password):", self.srv_pass) # 暫時註解，除非確認 config 有此欄位
        form.addRow("API 網址:", self.srv_api_url)
        form.addRow("地點編號:", self.srv_loc_id)
        form.addRow("人臉資料目錄:", self.srv_face_dir)

        layout.addWidget(group)
        layout.addStretch(1)

    def init_tab_recognition(self):
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        content = QWidget()
        scroll_area.setWidget(content)
        self.tab_recognition.setLayout(QVBoxLayout())
        self.tab_recognition.layout().addWidget(scroll_area)
        layout = QVBoxLayout()
        content.setLayout(layout)

        group_face, form_face = self.create_form_group("人臉辨識參數")

        self.min_face_in = FaceWidthInput()
        self.min_face_out = FaceWidthInput()
        self.max_face = FaceWidthInput()
        form_face.addRow("最小臉寬占比（入口，%）", self.min_face_in)
        form_face.addRow("最小臉寬占比（出口，%）", self.min_face_out)
        form_face.addRow("最大臉寬占比（共用，%）", self.max_face)

        layout.addWidget(group_face)

        group_filters, form_filters = self.create_form_group("辨識過濾")
        self.filter_checks = {}
        for key, (label, default, description) in RECOGNITION_FILTERS.items():
            checkbox = QCheckBox(label)
            checkbox.setChecked(default)
            checkbox.setAccessibleDescription(description)
            self.filter_checks[key] = checkbox
            detail = QLabel(description)
            detail.setWordWrap(True)
            detail.setStyleSheet("font-weight: normal;")
            row = QVBoxLayout()
            row.setSpacing(2)
            row.addWidget(checkbox)
            row.addWidget(detail)
            form_filters.addRow(row)
        layout.addWidget(group_filters)
        layout.addStretch(1)

    def init_tab_schedule(self):
        layout = QVBoxLayout()
        self.tab_schedule.setLayout(layout)

        # 說明
        info = QLabel(
            "說明：啟用後，所有啟用攝影機依模式同向作為入口或出口。\n依時間排程時，列表內時段為入口，列表外為出口。")
        info.setStyleSheet("color: gray;")
        layout.addWidget(info)

        # 開關
        self.chk_schedule_enable = QCheckBox("啟用排程控制")
        layout.addWidget(self.chk_schedule_enable)

        mode_box = QHBoxLayout()
        self.schedule_mode_group = QButtonGroup(self)
        self.radio_schedule = QRadioButton("依時間排程")
        self.radio_always_in = QRadioButton("僅作為入口")
        self.radio_always_out = QRadioButton("僅作為出口")
        self.schedule_mode_group.addButton(self.radio_schedule)
        self.schedule_mode_group.addButton(self.radio_always_in)
        self.schedule_mode_group.addButton(self.radio_always_out)
        self.radio_schedule.setChecked(True)
        mode_box.addWidget(self.radio_schedule)
        mode_box.addWidget(self.radio_always_in)
        mode_box.addWidget(self.radio_always_out)
        layout.addLayout(mode_box)
        for radio in (self.radio_schedule, self.radio_always_in, self.radio_always_out):
            radio.toggled.connect(self.update_schedule_mode)

        # 列表
        self.table_schedule = QTableWidget()
        self.table_schedule.setColumnCount(2)
        self.table_schedule.setHorizontalHeaderLabels(
            ["開始時間（時:分:秒）", "結束時間（時:分:秒）"])
        self.table_schedule.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table_schedule.verticalHeader().setDefaultSectionSize(48)
        layout.addWidget(self.table_schedule)

        # 操作按鈕
        btn_box = QHBoxLayout()
        self.btn_add_period = QPushButton("新增時段")
        self.btn_del_period = QPushButton("刪除選取")
        self.btn_add_period.clicked.connect(self.add_period_row)
        self.btn_del_period.clicked.connect(self.del_period_row)

        btn_box.addWidget(self.btn_add_period)
        btn_box.addWidget(self.btn_del_period)
        layout.addLayout(btn_box)

    def add_period_row(self, start="06:00:00", end="12:00:00"):
        row = self.table_schedule.rowCount()
        self.table_schedule.insertRow(row)
        self.table_schedule.setItem(row, 0, QTableWidgetItem(start))
        self.table_schedule.setItem(row, 1, QTableWidgetItem(end))
        self.update_schedule_mode()

    def del_period_row(self):
        row = self.table_schedule.currentRow()
        if row >= 0:
            self.table_schedule.removeRow(row)

    def update_schedule_mode(self):
        enabled = self.radio_schedule.isChecked()
        self.table_schedule.setEnabled(enabled)
        self.btn_add_period.setEnabled(enabled)
        self.btn_del_period.setEnabled(enabled)

    def init_tab_voice(self):
        layout = QVBoxLayout()
        self.tab_voice.setLayout(layout)

        group, form = self.create_form_group("語音播報內容")

        self.voice_in = QLineEdit()
        self.voice_out = QLineEdit()
        self.voice_clothes = QLineEdit()
        self.voice_prefix_cam0 = QLineEdit()
        self.voice_prefix_cam1 = QLineEdit()

        form.addRow("進入:", self.voice_in)
        form.addRow("離開:", self.voice_out)
        form.addRow("服裝提示:", self.voice_clothes)
        form.addRow("排程提示前綴 - 攝影機1:", self.voice_prefix_cam0)
        form.addRow("排程提示前綴 - 攝影機2:", self.voice_prefix_cam1)

        layout.addWidget(group)
        layout.addStretch(1)

    def init_tab_network(self):
        layout = QVBoxLayout()
        self.tab_network.setLayout(layout)

        # 本機 IP
        group_ip, form_ip = self.create_form_group("本機網路設定")
        self.local_ip = QLineEdit()
        self.local_mask = QLineEdit()
        self.local_gateway = QLineEdit()
        self.btn_set_ip = QPushButton("套用 IP 設定至系統")
        self.btn_set_ip.clicked.connect(self.apply_system_ip)

        form_ip.addRow("IP 位址:", self.local_ip)
        form_ip.addRow("子網路遮罩:", self.local_mask)
        form_ip.addRow("預設閘道:", self.local_gateway)
        form_ip.addRow("", self.btn_set_ip)
        layout.addWidget(group_ip)

        # 進階
        group_adv, form_adv = self.create_form_group("進階整合")
        self.door_api = QLineEdit()
        self.door_api.setPlaceholderText("例: 192.168.0.100 (輸入 0 表示不啟用)")
        self.chk_excel = QCheckBox("啟用 Excel API")

        door_hint = QLabel("系統將自動組成 http://{IP}:1880/open_door")
        door_hint.setStyleSheet("color: gray; font-size: 14pt;")

        form_adv.addRow("開門裝置 IP:", self.door_api)
        form_adv.addRow("", door_hint)
        form_adv.addRow(self.chk_excel)
        layout.addWidget(group_adv)
        layout.addStretch(1)

    def load_config(self):
        if not os.path.exists(CONFIG_PATH):
            QMessageBox.critical(self, "錯誤", f"找不到設定檔: {CONFIG_PATH}")
            return

        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                self.config_data = json.load(f)

            cfg = self.config_data

            # Tab 1: Basic
            self.in_camera_edit.setText(
                cfg.get("cameraIP", {}).get("in_camera", ""))
            self.out_camera_edit.setText(
                cfg.get("cameraIP", {}).get("out_camera", ""))

            # (解析度現在由 Qt 自動偵測)

            theme = cfg.get("theme", "dark")
            idx = 0 if theme == "dark" else 1
            self.combo_theme.setCurrentIndex(idx)
            self.chk_hazard_notice.setChecked(cfg.get("hazard_notice_enabled", False) is True)
            self.hazard_notice_seconds.setValue(int(cfg.get("hazard_notice_seconds", 5)))
            self.hazard_notice_seconds.setEnabled(self.chk_hazard_notice.isChecked())

            self.chk_clothes.setChecked(cfg.get("Clothes_detection", False))
            self.clothes_gate_mode.setCurrentIndex(
                self.clothes_gate_mode.findData(clothes_gate_mode(cfg)))
            self.clothes_gate_mode.setEnabled(self.chk_clothes.isChecked())
            for key, value in clothes_thresholds(cfg).items():
                self.clothes_threshold_inputs[key].setValue(value)
            self.chk_clothes_show.setChecked(cfg.get("Clothes_show", False))
            self.chk_long_distance.setChecked(cfg.get("Long_distance_mode", False))
            self.clothes_gate_hold_seconds.setValue(
                float(cfg.get("Clothes_gate_hold_seconds", 2.0)))
            self.chk_qrcode.setChecked(
                cfg.get("qrcode_mode", False))  # [2026-02-04 Feature]
            self.chk_full_screen.setChecked(cfg.get("full_screen", False))
            self.chk_auto_open.setChecked(cfg.get("auto_open", False))

            # Tab 2: Server
            srv = cfg.get("Server", {})
            self.srv_ip.setText(srv.get("ip", ""))
            self.srv_user.setText(srv.get("username", ""))
            # self.srv_pass.setText(srv.get("password", ""))
            self.srv_api_url.setText(srv.get("API_url", ""))
            self.srv_loc_id.setValue(int(srv.get("location_ID", 1)))
            self.srv_face_dir.setText(srv.get("face_data_dir", ""))

            # Tab 3: Recognition
            in_min, out_min, maximum = face_width_percentages(cfg)
            self.min_face_in.setValue(in_min)
            self.min_face_out.setValue(out_min)
            self.max_face.setValue(maximum)
            for key, enabled in recognition_filters(cfg).items():
                self.filter_checks[key].setChecked(enabled)


            # Tab 4: Schedule (Multi-period)
            sched = cfg.get("Schedule", {})
            self.chk_schedule_enable.setChecked(sched.get("enabled", False))
            mode = sched.get("mode", "schedule")
            if mode == "always_in":
                self.radio_always_in.setChecked(True)
            elif mode == "always_out":
                self.radio_always_out.setChecked(True)
            else:
                self.radio_schedule.setChecked(True)

            self.table_schedule.setRowCount(0)
            periods = sched.get("in_periods", [])
            # Fallback for old single period
            if not periods and "in_start" in sched:
                periods = [
                    {"start": sched["in_start"], "end": sched["in_end"]}]

            for p in periods:
                self.add_period_row(p.get("start", "00:00"),
                                    p.get("end", "00:00"))
            self.update_schedule_mode()

            # Tab 5: Voice
            say = cfg.get("say", {})
            self.voice_in.setText(say.get("in", ""))
            self.voice_out.setText(say.get("out", ""))
            self.voice_clothes.setText(say.get("clothes", ""))
            prefixes = cfg.get("camera_voice_prefix", {"0": "攝影機1", "1": "攝影機2"})
            self.voice_prefix_cam0.setText(str(prefixes.get("0", "")))
            self.voice_prefix_cam1.setText(str(prefixes.get("1", "")))

            # Tab 6: Network
            ip_set = cfg.get("ip_set", {})
            self.local_ip.setText(ip_set.get("ip_address", ""))
            self.local_mask.setText(ip_set.get("ip_mask", ""))
            self.local_gateway.setText(ip_set.get("ip_gateway", ""))

            door_raw = str(cfg.get("door", "0"))
            # 向下相容：若存的是完整 URL，自動擷取 IP
            if door_raw.startswith("http"):
                try:
                    from urllib.parse import urlparse
                    parsed = urlparse(door_raw)
                    door_raw = parsed.hostname or "0"
                except Exception:
                    pass
            self.door_api.setText(door_raw)
            self.chk_excel.setChecked(cfg.get("excel_api_enabled", False))

        except Exception as e:
            QMessageBox.warning(self, "警告", f"讀取設定檔時發生錯誤:\n{e}")

    def save_config(self):
        try:
            cfg = self.config_data

            # Basic
            cfg["cameraIP"]["in_camera"] = self.in_camera_edit.text().strip()
            cfg["cameraIP"]["out_camera"] = self.out_camera_edit.text().strip()

            # (解析度現在由 Qt 自動偵測)

            theme_idx = self.combo_theme.currentIndex()
            cfg["theme"] = "dark" if theme_idx == 0 else "light"
            cfg["hazard_notice_enabled"] = self.chk_hazard_notice.isChecked()
            cfg["hazard_notice_seconds"] = self.hazard_notice_seconds.value()

            cfg["Clothes_detection"] = self.chk_clothes.isChecked()
            cfg["Clothes_gate_mode"] = self.clothes_gate_mode.currentData()
            cfg.update({key: field.value() for key, field in self.clothes_threshold_inputs.items()})
            cfg["Clothes_show"] = self.chk_clothes_show.isChecked()
            cfg["Long_distance_mode"] = self.chk_long_distance.isChecked()
            cfg["Clothes_gate_hold_seconds"] = self.clothes_gate_hold_seconds.value()
            # [2026-02-04 Feature]
            cfg["qrcode_mode"] = self.chk_qrcode.isChecked()
            cfg["full_screen"] = self.chk_full_screen.isChecked()
            cfg["auto_open"] = self.chk_auto_open.isChecked()

            # Server
            if "Server" not in cfg:
                cfg["Server"] = {}
            cfg["Server"]["ip"] = self.srv_ip.text()
            cfg["Server"]["username"] = self.srv_user.text()
            cfg["Server"]["API_url"] = self.srv_api_url.text()
            cfg["Server"]["location_ID"] = self.srv_loc_id.value()
            cfg["Server"]["face_data_dir"] = self.srv_face_dir.text()

            # Recognition
            cfg["max_face_percent"] = self.max_face.value()
            cfg["recognition_filters"] = {
                key: checkbox.isChecked() for key, checkbox in self.filter_checks.items()
            }

            if "inCamera" not in cfg:
                cfg["inCamera"] = {}
            if "outCamera" not in cfg:
                cfg["outCamera"] = {}
            cfg["inCamera"]["min_face_percent"] = self.min_face_in.value()
            cfg["outCamera"]["min_face_percent"] = self.min_face_out.value()
            face_width_percentages(cfg)

            # Schedule
            if "Schedule" not in cfg:
                cfg["Schedule"] = {}
            cfg["Schedule"]["enabled"] = self.chk_schedule_enable.isChecked()
            if self.radio_always_in.isChecked():
                cfg["Schedule"]["mode"] = "always_in"
            elif self.radio_always_out.isChecked():
                cfg["Schedule"]["mode"] = "always_out"
            else:
                cfg["Schedule"]["mode"] = "schedule"

            periods = []
            for r in range(self.table_schedule.rowCount()):
                start = self.table_schedule.item(r, 0).text()
                end = self.table_schedule.item(r, 1).text()
                periods.append({"start": start, "end": end})

            cfg["Schedule"]["in_periods"] = periods
            # Clear old keys to avoid confusion
            if "in_start" in cfg["Schedule"]:
                del cfg["Schedule"]["in_start"]
            if "in_end" in cfg["Schedule"]:
                del cfg["Schedule"]["in_end"]

            # Voice
            if "say" not in cfg:
                cfg["say"] = {}
            cfg["say"]["in"] = self.voice_in.text()
            cfg["say"]["out"] = self.voice_out.text()
            cfg["say"]["clothes"] = self.voice_clothes.text()
            cfg["camera_voice_prefix"] = {
                "0": self.voice_prefix_cam0.text().strip(),
                "1": self.voice_prefix_cam1.text().strip(),
            }

            # Network
            if "ip_set" not in cfg:
                cfg["ip_set"] = {}
            cfg["ip_set"]["ip_address"] = self.local_ip.text()
            cfg["ip_set"]["ip_mask"] = self.local_mask.text()
            cfg["ip_set"]["ip_gateway"] = self.local_gateway.text()

            cfg["door"] = self.door_api.text()
            cfg["excel_api_enabled"] = self.chk_excel.isChecked()

            # Write to file
            save_config(CONFIG_PATH, cfg)

            # 手動觸發 service 更新（如果螢幕配置有變更）
            # (已移除，因為 service 不再依賴 config_window)

            # Auto restart
            self.restart_system()

        except Exception as e:
            QMessageBox.critical(self, "儲存失敗", str(e))

    def apply_system_ip(self):
        # 呼叫外部 ip_set 模組 (需確保該模組存在)
        try:
            from setting.ip_set import set_ip
            ip = self.local_ip.text()
            mask = self.local_mask.text()
            gw = self.local_gateway.text()

            ret = QMessageBox.question(
                self, "確認", f"即將修改本機 IP 為 {ip}，這可能會導致網路中斷。\n確定執行？")
            if ret == QMessageBox.Yes:
                re = set_ip(ip, mask, gw)
                if int(re) == 0:
                    QMessageBox.information(self, "成功", "IP 修改指令已發送。")
                else:
                    QMessageBox.warning(self, "失敗", f"IP 修改失敗，代碼: {re}")
        except ImportError:
            QMessageBox.warning(self, "錯誤", "找不到 setting.ip_set 模組")
        except Exception as e:
            QMessageBox.critical(self, "錯誤", str(e))

    def restart_system(self):
        QMessageBox.information(self, "重啟中", "設定已儲存。\n系統正在重啟以套用變更...")

        global IS_RESTARTING
        IS_RESTARTING = True

        # [2026-01-30 Fix] Soft Reload via SIGHUP
        try:
            # 使用 pkill 發送 SIGHUP 訊號給 main.py
            # -f: match command line
            res = subprocess.run(["pkill", "-HUP", "-f", "main.py"])

            if res.returncode != 0:
                QMessageBox.warning(
                    self, "警告", "找不到正在運行的主程式 (main.py)。\n請確認主程式是否已啟動。")

        except Exception as e:
            QMessageBox.critical(self, "錯誤", f"發送訊號失敗: {e}")

        sys.exit(0)


    def closeEvent(self, event):
        """Ensure application quits when window is closed."""
        QApplication.quit()
        event.accept()


if __name__ == "__main__":
    from PyQt5.QtWidgets import QApplication
    app = QApplication(sys.argv)
    app.setFont(QFont("Microsoft JhengHei", FIELD_FONT_SIZE))

    # 全域樣式 (Dark Theme 雛形)
    app.setStyleSheet("""
        * { font-family: 'Noto Sans CJK TC', 'Microsoft JhengHei', sans-serif; }
        QWidget { background-color: #2b2b2b; color: #ffffff; }
        QLineEdit { background-color: #3b3b3b; border: 1px solid #555; padding: 5px; color: white; }
        QTableWidget { background-color: #3b3b3b; gridline-color: #555; color: white; }
        QHeaderView::section { background-color: #444; padding: 4px; border: 1px solid #555; color: white; }
        QTabWidget::pane { border: 1px solid #444; }
        QTabBar::tab { background: #3b3b3b; color: #aaa; padding: 8px 20px; }
        QTabBar::tab:selected { background: #505050; color: white; }
        QGroupBox { border: 1px solid #555; margin-top: 20px; font-weight: bold; }
        QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top center; padding: 0 10px; }
    """)

    window = ConfigWindow()
    window.show()
    sys.exit(app.exec_())
