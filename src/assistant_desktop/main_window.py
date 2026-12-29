"""PySide6 desktop UI (Task Control, Model Picker, Memory/History/Routines)."""

from __future__ import annotations

from PySide6.QtCore import Qt, Slot
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from assistant_core.schemas import ActionProposal, PolicyResult, TaskRecord, TaskState
from assistant_desktop.bridge import AsyncCoreBridge
from assistant_desktop.hotkeys import GlobalHotkeyManager
from assistant_desktop.model_catalog import (
    CLOUD_SCREENSHOT_WARNING,
    DEFAULT_OLLAMA_BASE,
    ModelEntry,
    ModelTestResult,
)
from assistant_desktop.voice import LocalVoiceListener

_STYLESHEET = """
QMainWindow, QWidget {
    background-color: #16181d;
    color: #e6e9ef;
    font-family: "Segoe UI", sans-serif;
    font-size: 13px;
}
QGroupBox {
    border: 1px solid #2d323d;
    border-radius: 6px;
    margin-top: 10px;
    padding: 10px;
    font-weight: 600;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: #a9b4c8;
}
QLineEdit, QPlainTextEdit, QComboBox, QTableWidget {
    background-color: #1f232b;
    border: 1px solid #323846;
    border-radius: 5px;
    padding: 6px;
    color: #e6e9ef;
}
QPushButton {
    background-color: #2f5fb8;
    border: none;
    border-radius: 5px;
    padding: 7px 14px;
    color: #ffffff;
    font-weight: 600;
}
QPushButton:hover { background-color: #3d71d1; }
QPushButton:disabled { background-color: #2a2f3a; color: #6c7486; }
QPushButton#dangerBtn { background-color: #b43c3c; }
QPushButton#dangerBtn:hover { background-color: #cf4a4a; }
QPushButton#warnBtn { background-color: #a16b1f; }
QPushButton#warnBtn:hover { background-color: #bf8129; }
QPushButton#secondaryBtn { background-color: #343b49; }
QPushButton#secondaryBtn:hover { background-color: #434b5c; }
QHeaderView::section {
    background-color: #232833;
    border: none;
    border-bottom: 1px solid #323846;
    padding: 6px;
    color: #b8c2d4;
    font-weight: 600;
}
QTabWidget::pane { border: 1px solid #2d323d; border-radius: 4px; }
QTabBar::tab {
    background: #1f232b;
    color: #a9b4c8;
    padding: 8px 18px;
    border-top-left-radius: 5px;
    border-top-right-radius: 5px;
    margin-right: 2px;
}
QTabBar::tab:selected { background: #2f5fb8; color: #ffffff; }
"""


class MainWindow(QMainWindow):
    def __init__(
        self,
        bridge: AsyncCoreBridge,
        hotkeys: GlobalHotkeyManager | None = None,
        voice: LocalVoiceListener | None = None,
    ) -> None:
        super().__init__()
        self.bridge = bridge
        self.hotkeys = hotkeys
        self.voice = voice or LocalVoiceListener(parent=self)
        self._loaded_models: list[ModelEntry] = []

        self.setWindowTitle("Personal Computer-Use Assistant (Desktop)")
        self.resize(1120, 760)
        self.setStyleSheet(_STYLESHEET)

        central = QWidget()
        root = QVBoxLayout(central)

        # Header bar: active model + hotkey status
        header = QHBoxLayout()
        self.active_model_label = QLabel()
        self.active_model_label.setStyleSheet("font-weight: 600; color: #9ec0ff;")
        self.hotkey_status_label = QLabel("Hotkeys: not started")
        self.hotkey_status_label.setStyleSheet("color: #9aa5b8; font-size: 12px;")
        header.addWidget(self.active_model_label)
        header.addStretch()
        header.addWidget(self.hotkey_status_label)
        root.addLayout(header)

        # Cloud warning banner (hidden for local models)
        self.cloud_warning_banner = QLabel(CLOUD_SCREENSHOT_WARNING)
        self.cloud_warning_banner.setWordWrap(True)
        self.cloud_warning_banner.setStyleSheet(
            "background-color: #4a3512; border: 1px solid #c9922c; color: #ffe29e; "
            "border-radius: 5px; padding: 8px; font-weight: 600;"
        )
        root.addWidget(self.cloud_warning_banner)

        # Tabs
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_task_tab(), "Task Control")
        self.tabs.addTab(self._build_model_picker_tab(), "Model Picker")
        self.tabs.addTab(self._build_memory_history_tab(), "Memory, History & Routines")
        root.addWidget(self.tabs)

        self.setCentralWidget(central)
        self._connect_signals()
        self._on_active_model_changed(self.bridge.active_model)
        self._refresh_memory_table()
        self._refresh_history_table()
        self._refresh_routines_table()
        self.bridge.load_phone_models()

    # ------------------------------------------------------------------
    # Tab 1: Task Control
    # ------------------------------------------------------------------

    def _build_task_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        # Safety config row (driver + allowlist)
        cfg_box = QGroupBox("Driver & Allowlist (Default Deny — no money rule cannot be overridden)")
        cfg_layout = QHBoxLayout(cfg_box)
        self.driver_combo = QComboBox()
        self.driver_combo.addItem("FakeDevice (Safe Simulation)", "fake")
        self.driver_combo.addItem("Windows Desktop (Dry-Run)", "desktop_dry_run")
        self.driver_combo.addItem("Windows Desktop (Live)", "desktop_live")
        self.driver_combo.currentIndexChanged.connect(self._on_driver_mode_changed)

        self.allow_apps_edit = QLineEdit()
        self.allow_apps_edit.setPlaceholderText("Allowed apps (comma-separated, e.g. notepad.exe)")
        self.allow_domains_edit = QLineEdit()
        self.allow_domains_edit.setPlaceholderText("Allowed domains (e.g. example.com)")
        apply_btn = QPushButton("Apply Allowlist")
        apply_btn.setObjectName("secondaryBtn")
        apply_btn.clicked.connect(self._on_apply_allowlist)

        cfg_layout.addWidget(QLabel("Driver:"))
        cfg_layout.addWidget(self.driver_combo)
        cfg_layout.addWidget(self.allow_apps_edit, 2)
        cfg_layout.addWidget(self.allow_domains_edit, 1)
        cfg_layout.addWidget(apply_btn)
        layout.addWidget(cfg_box)

        # Goal intake
        goal_row = QHBoxLayout()
        self.goal_edit = QLineEdit()
        self.goal_edit.setPlaceholderText("Enter a task goal (financial & OTP tasks are refused automatically)...")
        self.goal_edit.returnPressed.connect(self._on_submit_task)
        self.submit_btn = QPushButton("Submit Task")
        self.submit_btn.clicked.connect(self._on_submit_task)
        goal_row.addWidget(self.goal_edit, 1)
        goal_row.addWidget(self.submit_btn)
        layout.addLayout(goal_row)

        # Local offline voice row (Vosk + sounddevice; keywords bypass LLM)
        voice_box = QGroupBox("Local Voice Input & Stop Keywords (Offline Vosk — keywords bypass LLM)")
        voice_layout = QHBoxLayout(voice_box)
        self.voice_model_btn = QPushButton("Select Vosk Model Folder")
        self.voice_model_btn.setObjectName("secondaryBtn")
        self.voice_model_btn.clicked.connect(self._on_pick_voice_model)
        self.voice_dictate_btn = QPushButton("Dictate Goal: OFF")
        self.voice_dictate_btn.setObjectName("secondaryBtn")
        self.voice_dictate_btn.setCheckable(True)
        self.voice_dictate_btn.toggled.connect(self._on_toggle_voice_dictate)
        self.voice_guard_btn = QPushButton("Voice Keywords: OFF")
        self.voice_guard_btn.setObjectName("secondaryBtn")
        self.voice_guard_btn.setCheckable(True)
        self.voice_guard_btn.toggled.connect(self._on_toggle_voice_guard)
        self.voice_status_label = QLabel("Voice: off (keywords: stop, pause, resume, discard)")
        self.voice_status_label.setStyleSheet("color: #9aa5b8; font-size: 12px;")
        voice_layout.addWidget(self.voice_model_btn)
        voice_layout.addWidget(self.voice_dictate_btn)
        voice_layout.addWidget(self.voice_guard_btn)
        voice_layout.addWidget(self.voice_status_label, 1)
        layout.addWidget(voice_box)

        # Approval proposal box
        self.proposal_box = QGroupBox("Task Proposal (Requires Your Approval Before Start)")
        prop_layout = QVBoxLayout(self.proposal_box)
        self.proposal_text = QPlainTextEdit()
        self.proposal_text.setReadOnly(True)
        self.proposal_text.setMaximumHeight(110)
        self.proposal_text.setPlaceholderText("Submit a task or select a routine to review its goal, allowed apps, and planned steps.")
        self.approve_btn = QPushButton("Approve & Start")
        self.approve_btn.setEnabled(False)
        self.approve_btn.clicked.connect(self.bridge.approve_task)
        prop_layout.addWidget(self.proposal_text)
        prop_btn_row = QHBoxLayout()
        prop_btn_row.addWidget(self.approve_btn)
        prop_btn_row.addStretch()
        prop_layout.addLayout(prop_btn_row)
        layout.addWidget(self.proposal_box)

        # Status & direct control buttons (never go through LLM)
        ctrl_box = QGroupBox("Direct Controls (bypass LLM)")
        ctrl_layout = QHBoxLayout(ctrl_box)
        self.state_label = QLabel("State: idle")
        self.state_label.setStyleSheet("font-weight: 700; font-size: 14px;")
        self.steps_label = QLabel("Steps: 0 / 30")

        self.pause_btn = QPushButton("Pause (Ctrl+Alt+P)")
        self.pause_btn.setObjectName("warnBtn")
        self.pause_btn.clicked.connect(self.bridge.pause_task)

        self.resume_btn = QPushButton("Resume (Ctrl+Alt+R)")
        self.resume_btn.clicked.connect(self.bridge.resume_task)

        self.stop_btn = QPushButton("Stop (Ctrl+Alt+S)")
        self.stop_btn.setObjectName("dangerBtn")
        self.stop_btn.clicked.connect(lambda: self.bridge.stop_task("Stopped via UI button"))

        self.discard_btn = QPushButton("Discard (Ctrl+Alt+D)")
        self.discard_btn.setObjectName("dangerBtn")
        self.discard_btn.clicked.connect(self.bridge.discard_task)

        ctrl_layout.addWidget(self.state_label)
        ctrl_layout.addSpacing(12)
        ctrl_layout.addWidget(self.steps_label)
        ctrl_layout.addStretch()
        ctrl_layout.addWidget(self.pause_btn)
        ctrl_layout.addWidget(self.resume_btn)
        ctrl_layout.addWidget(self.stop_btn)
        ctrl_layout.addWidget(self.discard_btn)
        layout.addWidget(ctrl_box)

        # Activity log
        log_box = QGroupBox("Activity Log")
        log_layout = QVBoxLayout(log_box)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        log_layout.addWidget(self.log_view)
        layout.addWidget(log_box, 1)

        return tab

    # ------------------------------------------------------------------
    # Tab 2: Model Picker
    # ------------------------------------------------------------------

    def _build_model_picker_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        hw = self.bridge.hardware
        hw_label = QLabel(
            f"Detected Hardware: {hw.os_name} | {hw.ram_gb:.1f} GB RAM | "
            f"{hw.gpu_name} ({hw.vram_gb:.1f} GB VRAM) | Default Ollama context: 8192"
        )
        hw_label.setStyleSheet("color: #b8c2d4;")
        layout.addWidget(hw_label)

        # Ollama section
        ollama_box = QGroupBox("Local Ollama (Loopback Only: 127.0.0.1:11434)")
        ollama_layout = QHBoxLayout(ollama_box)
        self.ollama_base_edit = QLineEdit(DEFAULT_OLLAMA_BASE)
        refresh_ollama_btn = QPushButton("List Installed (/api/tags)")
        refresh_ollama_btn.clicked.connect(
            lambda: self.bridge.refresh_ollama_models(self.ollama_base_edit.text().strip())
        )
        self.pull_name_edit = QLineEdit()
        self.pull_name_edit.setPlaceholderText("Model tag to pull, e.g. gemma4:e4b")
        self.pull_btn = QPushButton("Pull")
        self.pull_btn.clicked.connect(self._on_pull_ollama)
        self.pull_cancel_btn = QPushButton("Cancel Pull")
        self.pull_cancel_btn.setObjectName("dangerBtn")
        self.pull_cancel_btn.setEnabled(False)
        self.pull_cancel_btn.clicked.connect(self.bridge.cancel_ollama_pull)
        self.pull_progress = QProgressBar()
        self.pull_progress.setValue(0)
        self.pull_progress.setMaximumWidth(180)
        self.pull_status_label = QLabel("")

        ollama_layout.addWidget(self.ollama_base_edit, 1)
        ollama_layout.addWidget(refresh_ollama_btn)
        ollama_layout.addWidget(self.pull_name_edit, 1)
        ollama_layout.addWidget(self.pull_btn)
        ollama_layout.addWidget(self.pull_cancel_btn)
        ollama_layout.addWidget(self.pull_progress)
        ollama_layout.addWidget(self.pull_status_label)
        layout.addWidget(ollama_box)

        # Cloud + phone section
        cloud_box = QGroupBox("Cloud Providers (Your Own API Keys — Stored in OS Keystore) & Phone Models")
        cloud_layout = QHBoxLayout(cloud_box)
        self.cloud_provider_combo = QComboBox()
        self.cloud_provider_combo.addItems(["openai", "anthropic", "gemini", "openrouter"])
        self.api_key_edit = QLineEdit()
        self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key_edit.setPlaceholderText("Enter API key (saved to Windows Credential Manager)")
        save_key_btn = QPushButton("Save Key")
        save_key_btn.setObjectName("secondaryBtn")
        save_key_btn.clicked.connect(self._on_save_api_key)
        del_key_btn = QPushButton("Delete Key")
        del_key_btn.setObjectName("secondaryBtn")
        del_key_btn.clicked.connect(self._on_delete_api_key)
        load_cloud_btn = QPushButton("List Cloud Models")
        load_cloud_btn.clicked.connect(
            lambda: self.bridge.load_cloud_models(self.cloud_provider_combo.currentText())
        )
        phone_btn = QPushButton("Phone .litertlm List")
        phone_btn.setObjectName("secondaryBtn")
        phone_btn.clicked.connect(self.bridge.load_phone_models)

        cloud_layout.addWidget(self.cloud_provider_combo)
        cloud_layout.addWidget(self.api_key_edit, 1)
        cloud_layout.addWidget(save_key_btn)
        cloud_layout.addWidget(del_key_btn)
        cloud_layout.addWidget(load_cloud_btn)
        cloud_layout.addWidget(phone_btn)
        layout.addWidget(cloud_box)

        # Models table
        self.models_table = QTableWidget(0, 6)
        self.models_table.setHorizontalHeaderLabels(
            ["Model", "Location", "Vision", "Tools", "Fits This Device", "Notes / Reason"]
        )
        self.models_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.models_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.models_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.models_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.models_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.models_table, 1)

        # Action row
        action_row = QHBoxLayout()
        self.use_model_btn = QPushButton("Use Selected Model")
        self.use_model_btn.clicked.connect(self._on_use_selected_model)
        self.test_model_btn = QPushButton("Test (Harmless Sample Screenshot)")
        self.test_model_btn.setObjectName("secondaryBtn")
        self.test_model_btn.clicked.connect(self._on_test_selected_model)
        self.model_test_label = QLabel("")
        action_row.addWidget(self.use_model_btn)
        action_row.addWidget(self.test_model_btn)
        action_row.addWidget(self.model_test_label, 1)
        layout.addLayout(action_row)

        return tab

    # ------------------------------------------------------------------
    # Tab 3: Memory, History & Routines
    # ------------------------------------------------------------------

    def _build_memory_history_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        splitter = QSplitter(Qt.Orientation.Vertical)

        # Memory panel
        mem_box = QGroupBox("Memory (Explicit Approval Only — Secrets/OTPs/PINs/Cards Blocked)")
        mem_layout = QVBoxLayout(mem_box)
        self.mem_table = QTableWidget(0, 3)
        self.mem_table.setHorizontalHeaderLabels(["Fact", "Tags", "Updated"])
        self.mem_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.mem_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.mem_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.mem_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.mem_table.itemSelectionChanged.connect(self._on_memory_selected)
        mem_layout.addWidget(self.mem_table)

        mem_form = QHBoxLayout()
        self.mem_content_edit = QLineEdit()
        self.mem_content_edit.setPlaceholderText("Fact about you (e.g. Prefer bullet points in notes)")
        self.mem_tags_edit = QLineEdit()
        self.mem_tags_edit.setPlaceholderText("Tags (comma-separated)")
        self.mem_approve_chk = QCheckBox("I explicitly approve saving this")
        mem_add_btn = QPushButton("Add")
        mem_add_btn.clicked.connect(self._on_add_memory)
        mem_edit_btn = QPushButton("Update")
        mem_edit_btn.setObjectName("secondaryBtn")
        mem_edit_btn.clicked.connect(self._on_update_memory)
        mem_del_btn = QPushButton("Delete")
        mem_del_btn.setObjectName("dangerBtn")
        mem_del_btn.clicked.connect(self._on_delete_memory)

        mem_form.addWidget(self.mem_content_edit, 2)
        mem_form.addWidget(self.mem_tags_edit, 1)
        mem_form.addWidget(self.mem_approve_chk)
        mem_form.addWidget(mem_add_btn)
        mem_form.addWidget(mem_edit_btn)
        mem_form.addWidget(mem_del_btn)
        mem_layout.addLayout(mem_form)
        splitter.addWidget(mem_box)

        # History & Routines split horizontally
        lower = QSplitter(Qt.Orientation.Horizontal)

        hist_box = QGroupBox("Task History")
        hist_layout = QVBoxLayout(hist_box)
        search_row = QHBoxLayout()
        self.hist_search_edit = QLineEdit()
        self.hist_search_edit.setPlaceholderText("Search task history...")
        self.hist_search_edit.textChanged.connect(self._refresh_history_table)
        search_row.addWidget(self.hist_search_edit)
        hist_layout.addLayout(search_row)

        self.hist_table = QTableWidget(0, 3)
        self.hist_table.setHorizontalHeaderLabels(["Goal", "State", "Updated"])
        self.hist_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.hist_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.hist_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.hist_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.hist_table.itemSelectionChanged.connect(self._on_history_selected)
        hist_layout.addWidget(self.hist_table)

        self.hist_detail = QPlainTextEdit()
        self.hist_detail.setReadOnly(True)
        self.hist_detail.setMaximumHeight(110)
        hist_layout.addWidget(self.hist_detail)

        hist_btns = QHBoxLayout()
        save_routine_btn = QPushButton("Save as Routine")
        save_routine_btn.clicked.connect(self._on_save_task_as_routine)
        del_task_btn = QPushButton("Delete / Discard Task")
        del_task_btn.setObjectName("dangerBtn")
        del_task_btn.clicked.connect(self._on_delete_task)
        hist_btns.addWidget(save_routine_btn)
        hist_btns.addWidget(del_task_btn)
        hist_layout.addLayout(hist_btns)
        lower.addWidget(hist_box)

        rt_box = QGroupBox("Saved Routines")
        rt_layout = QVBoxLayout(rt_box)
        self.routines_table = QTableWidget(0, 3)
        self.routines_table.setHorizontalHeaderLabels(["Name", "Goal", "Steps"])
        self.routines_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.routines_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.routines_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.routines_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        rt_layout.addWidget(self.routines_table)

        rt_btns = QHBoxLayout()
        run_rt_btn = QPushButton("Run Routine")
        run_rt_btn.clicked.connect(self._on_run_routine)
        ren_rt_btn = QPushButton("Rename")
        ren_rt_btn.setObjectName("secondaryBtn")
        ren_rt_btn.clicked.connect(self._on_rename_routine)
        del_rt_btn = QPushButton("Delete")
        del_rt_btn.setObjectName("dangerBtn")
        del_rt_btn.clicked.connect(self._on_delete_routine)
        rt_btns.addWidget(run_rt_btn)
        rt_btns.addWidget(ren_rt_btn)
        rt_btns.addWidget(del_rt_btn)
        rt_layout.addLayout(rt_btns)
        lower.addWidget(rt_box)

        splitter.addWidget(lower)
        layout.addWidget(splitter, 1)
        return tab

    # ------------------------------------------------------------------
    # Signal wiring
    # ------------------------------------------------------------------

    def _connect_signals(self) -> None:
        self.bridge.state_changed.connect(self._on_state_changed)
        self.bridge.task_updated.connect(self._on_task_updated)
        self.bridge.log_appended.connect(self._append_log)
        self.bridge.data_changed.connect(self._on_data_changed)
        self.bridge.confirmation_requested.connect(self._on_confirmation_requested)
        self.bridge.models_loaded.connect(self._on_models_loaded)
        self.bridge.ollama_pull_progress.connect(self._on_pull_progress)
        self.bridge.ollama_pull_finished.connect(self._on_pull_finished)
        self.bridge.model_test_finished.connect(self._on_model_test_finished)
        self.bridge.active_model_changed.connect(self._on_active_model_changed)
        self.bridge.error_occurred.connect(self._on_error)

        if self.hotkeys is not None:
            self.hotkeys.pause_requested.connect(self.bridge.pause_task)
            self.hotkeys.resume_requested.connect(self.bridge.resume_task)
            self.hotkeys.stop_requested.connect(
                lambda: self.bridge.stop_task("Stopped via global hotkey")
            )
            self.hotkeys.discard_requested.connect(self.bridge.discard_task)
            self.hotkey_status_label.setText(self.hotkeys.status_message)

        self.voice.keyword_detected.connect(self._on_voice_keyword)
        self.voice.dictation_text.connect(self._on_voice_dictation)
        self.voice.status_changed.connect(self.voice_status_label.setText)

    # ------------------------------------------------------------------
    # Slots
    # ------------------------------------------------------------------

    @Slot(object)
    def _on_active_model_changed(self, entry: ModelEntry) -> None:
        kind = "Local" if entry.is_local else "Cloud"
        self.active_model_label.setText(f"Active LLM: {entry.display_name} [{kind}]")
        self.cloud_warning_banner.setVisible(not entry.is_local)

    @Slot(str, str, int)
    def _on_state_changed(self, state: str, end_reason: str, steps: int) -> None:
        suffix = f" — {end_reason}" if end_reason else ""
        self.state_label.setText(f"State: {state}{suffix}")
        self.steps_label.setText(f"Steps: {steps} / {self.bridge.policy.max_steps}")
        self.approve_btn.setEnabled(state == TaskState.AWAITING_APPROVAL.value)
        self.voice.active_task_mode = state in {
            TaskState.RUNNING.value,
            TaskState.PAUSED.value,
            TaskState.AWAITING_CONFIRMATION.value,
        }

    @Slot(object)
    def _on_task_updated(self, record: TaskRecord | None) -> None:
        if record is None:
            self.proposal_text.clear()
            self.approve_btn.setEnabled(False)
            return
        if record.plan is not None:
            steps_text = "\n".join(f"  {i}. {s}" for i, s in enumerate(record.plan.planned_steps, 1))
            self.proposal_text.setPlainText(
                f"Goal: {record.plan.goal}\n"
                f"Allowed apps: {record.plan.allowed_apps}\n"
                f"Allowed domains: {record.plan.allowed_domains}\n"
                f"Planned steps:\n{steps_text}"
            )
        else:
            self.proposal_text.setPlainText(
                f"Goal: {record.goal}\nState: {record.state.value}\nReason: {record.end_reason}"
            )
        self.approve_btn.setEnabled(record.state == TaskState.AWAITING_APPROVAL)

    @Slot(str)
    def _append_log(self, line: str) -> None:
        self.log_view.appendPlainText(line)

    @Slot()
    def _on_data_changed(self) -> None:
        self._refresh_memory_table()
        self._refresh_history_table()
        self._refresh_routines_table()

    @Slot(str, object, object)
    def _on_confirmation_requested(
        self, req_id: str, action: ActionProposal, verdict: PolicyResult
    ) -> None:
        answer = QMessageBox.question(
            self,
            "Confirm Sensitive Action",
            f"The assistant wants to execute a sensitive action:\n\n"
            f"Rule: {verdict.rule}\n"
            f"Action: {action.type} target={action.target!r} value={action.value!r}\n"
            f"Reason: {action.reason}\n\n"
            f"Allow this single action?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        self.bridge.resolve_confirmation(req_id, answer == QMessageBox.StandardButton.Yes)

    @Slot(str)
    def _on_error(self, message: str) -> None:
        self._append_log(f"[error] {message}")
        QMessageBox.warning(self, "Assistant Notice", message)

    def _on_driver_mode_changed(self) -> None:
        mode = str(self.driver_combo.currentData())
        self.bridge.set_driver_mode(mode)

    def _on_apply_allowlist(self) -> None:
        apps = [a.strip() for a in self.allow_apps_edit.text().split(",") if a.strip()]
        domains = [d.strip() for d in self.allow_domains_edit.text().split(",") if d.strip()]
        self.bridge.set_allowlist(apps, domains)

    def _on_submit_task(self) -> None:
        goal = self.goal_edit.text().strip()
        if not goal:
            return
        self.bridge.submit_task(goal)
        self.goal_edit.clear()

    def _on_pick_voice_model(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Extracted Vosk Model Folder")
        if not folder:
            return
        try:
            self.voice.set_model_path(folder)
            self.voice_status_label.setText(f"Voice model ready: {folder}")
        except Exception as exc:
            QMessageBox.warning(self, "Voice Model Error", str(exc))

    def _on_toggle_voice_dictate(self, enabled: bool) -> None:
        self.voice.dictate_mode = enabled
        self.voice_dictate_btn.setText("Dictate Goal: ON" if enabled else "Dictate Goal: OFF")
        if enabled:
            if not self.voice.start():
                self.voice_dictate_btn.setChecked(False)
        elif not self.voice_guard_btn.isChecked():
            self.voice.stop()

    def _on_toggle_voice_guard(self, enabled: bool) -> None:
        self.voice_guard_btn.setText("Voice Keywords: ON" if enabled else "Voice Keywords: OFF")
        if enabled:
            if not self.voice.start():
                self.voice_guard_btn.setChecked(False)
        elif not self.voice_dictate_btn.isChecked():
            self.voice.stop()

    @Slot(str)
    def _on_voice_keyword(self, command: str) -> None:
        self._append_log(f"[voice] Control keyword detected: {command!r} (bypassing LLM)")
        if command == "pause":
            self.bridge.pause_task()
        elif command == "resume":
            self.bridge.resume_task()
        elif command == "stop":
            self.bridge.stop_task("Stopped via local voice keyword")
        elif command == "discard":
            self.bridge.discard_task()

    @Slot(str, bool)
    def _on_voice_dictation(self, text: str, is_final: bool) -> None:
        if is_final:
            existing = self.goal_edit.text().strip()
            self.goal_edit.setText(f"{existing} {text}".strip() if existing else text)
            self._append_log(f"[voice] Dictated: {text}")

    # ------------------------------------------------------------------
    # Model Picker slots
    # ------------------------------------------------------------------

    def _on_pull_ollama(self) -> None:
        name = self.pull_name_edit.text().strip()
        if not name:
            return
        self.pull_btn.setEnabled(False)
        self.pull_cancel_btn.setEnabled(True)
        self.pull_progress.setValue(0)
        self.pull_status_label.setText("Starting pull...")
        self.bridge.start_ollama_pull(name, self.ollama_base_edit.text().strip())

    @Slot(str, int)
    def _on_pull_progress(self, status: str, pct: int) -> None:
        self.pull_progress.setValue(pct)
        self.pull_status_label.setText(status)

    @Slot(bool, str)
    def _on_pull_finished(self, ok: bool, message: str) -> None:
        self.pull_btn.setEnabled(True)
        self.pull_cancel_btn.setEnabled(False)
        self.pull_status_label.setText(message)
        if ok:
            self.bridge.refresh_ollama_models(self.ollama_base_edit.text().strip())

    def _on_save_api_key(self) -> None:
        provider = self.cloud_provider_combo.currentText()
        key = self.api_key_edit.text().strip()
        if not key:
            return
        try:
            self.bridge.save_provider_key(provider, key)
            self.api_key_edit.clear()
            QMessageBox.information(self, "Saved", f"Saved API key for {provider} in OS keystore.")
        except Exception as exc:
            QMessageBox.warning(self, "Keystore Error", str(exc))

    def _on_delete_api_key(self) -> None:
        provider = self.cloud_provider_combo.currentText()
        self.bridge.delete_provider_key(provider)
        QMessageBox.information(self, "Deleted", f"Removed API key for {provider} from OS keystore.")

    @Slot(str, list)
    def _on_models_loaded(self, _provider: str, entries: list[ModelEntry]) -> None:
        self._loaded_models = list(entries)
        self.models_table.setRowCount(len(entries))
        for row, entry in enumerate(entries):
            cols = [
                entry.display_name,
                "Local" if entry.is_local else "Cloud",
                "Yes" if entry.supports_vision else "No",
                "Yes" if entry.supports_tools else "No",
                entry.fit_label,
                entry.disabled_reason or entry.fit_detail,
            ]
            for col, text in enumerate(cols):
                item = QTableWidgetItem(text)
                if not entry.selectable:
                    item.setForeground(QColor("#737c8f"))
                    item.setToolTip(entry.disabled_reason or "Not suitable for this device.")
                else:
                    item.setToolTip(entry.fit_detail)
                self.models_table.setItem(row, col, item)

    def _selected_model(self) -> ModelEntry | None:
        row = self.models_table.currentRow()
        if 0 <= row < len(self._loaded_models):
            return self._loaded_models[row]
        return None

    def _on_use_selected_model(self) -> None:
        entry = self._selected_model()
        if entry is None:
            return
        if not entry.selectable:
            QMessageBox.warning(self, "Model Unavailable", entry.disabled_reason or "Unsuitable model.")
            return
        if not entry.is_local:
            reply = QMessageBox.warning(
                self,
                "Cloud Model Warning",
                f"{CLOUD_SCREENSHOT_WARNING}\n\nSwitch to {entry.display_name}?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        self.bridge.set_active_model(entry)

    def _on_test_selected_model(self) -> None:
        entry = self._selected_model() or self.bridge.active_model
        if not entry.is_local:
            reply = QMessageBox.warning(
                self,
                "Cloud Test Warning",
                f"Testing {entry.display_name} sends a harmless synthetic sample screenshot to {entry.provider}. Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        self.model_test_label.setText(f"Testing {entry.display_name}...")
        self.bridge.run_model_test(entry)

    @Slot(object)
    def _on_model_test_finished(self, result: ModelTestResult) -> None:
        prefix = "PASS" if result.ok else "FAIL"
        self.model_test_label.setText(f"[{prefix}] {result.message}")

    # ------------------------------------------------------------------
    # Memory / History / Routines slots
    # ------------------------------------------------------------------

    def _refresh_memory_table(self) -> None:
        facts = self.bridge.list_memory()
        self.mem_table.setRowCount(len(facts))
        for row, fact in enumerate(facts):
            item = QTableWidgetItem(fact.content)
            item.setData(Qt.ItemDataRole.UserRole, fact.memory_id)
            self.mem_table.setItem(row, 0, item)
            self.mem_table.setItem(row, 1, QTableWidgetItem(", ".join(fact.tags)))
            self.mem_table.setItem(row, 2, QTableWidgetItem(fact.updated_at.strftime("%Y-%m-%d %H:%M")))

    def _on_memory_selected(self) -> None:
        row = self.mem_table.currentRow()
        if row < 0:
            return
        self.mem_content_edit.setText(self.mem_table.item(row, 0).text())
        self.mem_tags_edit.setText(self.mem_table.item(row, 1).text())

    def _on_add_memory(self) -> None:
        tags = [t.strip() for t in self.mem_tags_edit.text().split(",") if t.strip()]
        try:
            self.bridge.add_memory(
                self.mem_content_edit.text(), tags, approved=self.mem_approve_chk.isChecked()
            )
            self.mem_content_edit.clear()
            self.mem_tags_edit.clear()
            self.mem_approve_chk.setChecked(False)
        except Exception as exc:
            QMessageBox.warning(self, "Memory Refused", str(exc))

    def _on_update_memory(self) -> None:
        row = self.mem_table.currentRow()
        if row < 0:
            return
        mem_id = str(self.mem_table.item(row, 0).data(Qt.ItemDataRole.UserRole))
        tags = [t.strip() for t in self.mem_tags_edit.text().split(",") if t.strip()]
        try:
            self.bridge.update_memory(mem_id, self.mem_content_edit.text(), tags)
        except Exception as exc:
            QMessageBox.warning(self, "Update Refused", str(exc))

    def _on_delete_memory(self) -> None:
        row = self.mem_table.currentRow()
        if row < 0:
            return
        mem_id = str(self.mem_table.item(row, 0).data(Qt.ItemDataRole.UserRole))
        self.bridge.delete_memory(mem_id)

    def _refresh_history_table(self) -> None:
        tasks = self.bridge.list_tasks(self.hist_search_edit.text())
        self.hist_table.setRowCount(len(tasks))
        for row, task in enumerate(tasks):
            item = QTableWidgetItem(task.goal)
            item.setData(Qt.ItemDataRole.UserRole, task.task_id)
            self.hist_table.setItem(row, 0, item)
            self.hist_table.setItem(row, 1, QTableWidgetItem(task.state.value))
            self.hist_table.setItem(row, 2, QTableWidgetItem(task.updated_at.strftime("%Y-%m-%d %H:%M")))

    def _selected_task_id(self) -> str | None:
        row = self.hist_table.currentRow()
        if row < 0:
            return None
        return str(self.hist_table.item(row, 0).data(Qt.ItemDataRole.UserRole))

    def _on_history_selected(self) -> None:
        tid = self._selected_task_id()
        if not tid:
            self.hist_detail.clear()
            return
        steps = self.bridge.store.list_steps(tid)
        msgs = self.bridge.store.list_messages(tid)
        lines = [f"Steps ({len(steps)}):"]
        for s in steps:
            act = f"{s.action.type} {s.action.target!r}" if s.action else "-"
            lines.append(f"  #{s.step_number} executed={s.executed} {act} ({s.note})")
        lines.append(f"Messages ({len(msgs)}):")
        for m in msgs:
            lines.append(f"  [{m.role}] {m.content}")
        self.hist_detail.setPlainText("\n".join(lines))

    def _on_save_task_as_routine(self) -> None:
        tid = self._selected_task_id()
        if not tid:
            return
        name, ok = QInputDialog.getText(self, "Save Routine", "Routine name:")
        if not ok or not name.strip():
            return
        try:
            self.bridge.save_task_as_routine(tid, name.strip())
        except Exception as exc:
            QMessageBox.warning(self, "Cannot Save Routine", str(exc))

    def _on_delete_task(self) -> None:
        tid = self._selected_task_id()
        if not tid:
            return
        self.bridge.delete_task(tid)
        self.hist_detail.clear()

    def _refresh_routines_table(self) -> None:
        routines = self.bridge.list_routines()
        self.routines_table.setRowCount(len(routines))
        for row, rt in enumerate(routines):
            item = QTableWidgetItem(rt.name)
            item.setData(Qt.ItemDataRole.UserRole, rt.routine_id)
            self.routines_table.setItem(row, 0, item)
            self.routines_table.setItem(row, 1, QTableWidgetItem(rt.goal))
            self.routines_table.setItem(row, 2, QTableWidgetItem(str(len(rt.steps))))

    def _selected_routine_id(self) -> str | None:
        row = self.routines_table.currentRow()
        if row < 0:
            return None
        return str(self.routines_table.item(row, 0).data(Qt.ItemDataRole.UserRole))

    def _on_run_routine(self) -> None:
        rid = self._selected_routine_id()
        if not rid:
            return
        routine = self.bridge.store.get_routine(rid)
        if routine is not None:
            self.tabs.setCurrentIndex(0)
            self.bridge.submit_routine(routine)

    def _on_rename_routine(self) -> None:
        rid = self._selected_routine_id()
        if not rid:
            return
        name, ok = QInputDialog.getText(self, "Rename Routine", "New routine name:")
        if ok and name.strip():
            self.bridge.rename_routine(rid, name.strip())

    def _on_delete_routine(self) -> None:
        rid = self._selected_routine_id()
        if rid:
            self.bridge.delete_routine(rid)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        self.voice.stop()
        if self.hotkeys is not None:
            self.hotkeys.stop()
        self.bridge.shutdown()
        event.accept()
