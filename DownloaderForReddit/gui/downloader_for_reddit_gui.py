"""
Downloader for Reddit takes a list of reddit users and subreddits and downloads content posted to reddit either by the
users or on the subreddits.


Copyright (C) 2017, Kyle Hickey


This file is part of the Downloader for Reddit.

Downloader for Reddit is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

Downloader for Reddit is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with Downloader for Reddit.  If not, see <http://www.gnu.org/licenses/>.
"""

import io
import logging
import os
import platform
from datetime import datetime

from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QCursor, QIcon, QPixmap
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSystemTrayIcon,
    QToolButton,
    QWidget,
)
from sqlalchemy import func, or_

from ..core import const
from ..core.cli import CLI
from ..core.errors import PERMANENT_ERRORS
from ..core.reddit_source import classify_listing_url, to_naive_utc
from ..customwidgets.link_cursor_handler import LinkCursorHandler
from ..database.model_manager import ModelManger
from ..database.models import (
    Content,
    ListAssociation,
    Post,
    RedditObject,
    RedditObjectList,
    Subreddit,
    User,
)
from ..gui import message_dialogs
from ..gui.about_dialog import AboutDialog
from ..gui.add_reddit_object_dialog import AddRedditObjectDialog
from ..gui.content_feed_panel import ContentFeedPanel
from ..gui.database_views.database_dialog import DatabaseDialog
from ..gui.database_views.database_statistics_dialog import DatabaseStatisticsDialog
from ..gui.existing_reddit_object_add_dialog import ExistingRedditObjectAddDialog
from ..gui.export_wizard import ExportWizard
from ..gui.ffmpeg_info_dialog import FfmpegInfoDialog
from ..gui.invalid_reddit_object_dialog import InvalidObject, InvalidRedditObjectDialog
from ..gui.settings.settings_dialog import SettingsDialog
from ..gui.tryitandsee_mine_download_status_dialog import (
    DownloadStatusDialog,  # [mine] feat(gui): download status window
)
from ..gui.update_dialog_gui import UpdateDialog
from ..guiresources.downloader_for_reddit_gui_auto import Ui_MainWindow
from ..messaging.content_feed_store import ContentFeedStore
from ..messaging.message import Message, MessagePriority, MessageType
from ..utils import (
    UpdateChecker,
    general_utils,
    imgur_utils,
    injector,
    system_util,
    video_merger,
)
from ..utils.anonymizer import get_anonymizer
from ..utils.updater_checker import DO_NOT_NOTIFY_LEVEL
from ..version import __version__
from ..viewmodels.follow_badge import FollowBadgeDelegate
from ..viewmodels.hyperlink_delegate import HyperlinkDelegate
from ..viewmodels.output_view_model import OutputViewModel
from ..viewmodels.reddit_object_list_model import RedditObjectListModel

# How many consecutive already-downloaded posts (in DOM order) ambient browsing must see on a
# tracked user's profile before treating their whole listing as covered -- see
# DownloaderForRedditGUI._match_and_queue_ambient_posts. A single known post isn't enough (a
# pinned post can put old, already-downloaded content ahead of a large undiscovered backlog); a
# run this long is far more likely to mean organic browsing has genuinely scrolled past the
# newest unseen content into already-covered territory.
_AMBIENT_KNOWN_STREAK_THRESHOLD = 6

# Tab order in object_tab_widget, which is also the download target selector -- the "Download"
# button downloads whichever list is on the visible tab.
USER_TAB_INDEX = 0
SUBREDDIT_TAB_INDEX = 1

# [mine] TODO: stub for a future "constrain users to subreddit list" GUI toggle -- was a radio
# button, removed along with the rest of the target radios when the lists became tabs. The
# download path it feeds (download_user_list_constrained) is untouched and still reachable from
# the Download menu. Same pattern as download_runner.FORCE_DOWNLOAD.
CONSTRAIN_USERS_TO_SUBREDDIT_LIST = False


class DownloaderForRedditGUI(QMainWindow, Ui_MainWindow):
    stop_download_signal = pyqtSignal(
        bool
    )  # bool indicates whether the stop is a hard stop or not
    # Carries a list[SubmissionData] from ambient_poll (background thread) to start_ambient_download
    # (GUI thread) -- object, not list, so PyQt passes the SubmissionData instances through as-is
    # rather than trying to convert them to QVariants.
    ambient_matches_found = pyqtSignal(object)
    # Emitted from whatever background thread just wrote to a reddit object outside a download
    # session, so the table repaints instead of showing stale values until the next download
    # finishes (finished_download_gui_shift is otherwise the only thing that refreshes it).
    reddit_object_changed = pyqtSignal()
    # Carries a tracked RedditObject's id from handle_ambient_posts (background thread) to
    # add_to_download (GUI thread) -- fires when the person manually navigates the shared tab
    # onto a tracked, download-enabled object's submissions listing themselves, so that gets the
    # same real download an app-initiated click/Download button gives it (see
    # docs/ARCHITECTURE.md's "Ambient downloader" section).
    scroll_eligible_navigation = pyqtSignal(int)

    def __init__(self, queue, receiver, download_runner):
        """
        The main GUI window that all interaction is done through.

        :param queue: An instance of the queue initialized in the "main" function and passed to the main GUI window in
         order to update the main GUI output box.
        :param receiver: The receiver that is initialized in the "main" function and moved to another thread.  This
        keeps the queue updated with fresh output from all throughout the program.
        :param download_runner: The standing DownloadRunner (see main.py) that owns the extraction/download
        thread pool for the process lifetime -- explicit downloads and ambient extraction both queue work onto it.
        """
        QMainWindow.__init__(self)
        self.setupUi(self)
        self.logger = logging.getLogger(f"DownloaderForReddit.{__name__}")
        self.version = __version__
        self.failed_list = []
        self.last_downloaded_objects = {}
        self.potential_downloads = 0
        self.downloaded = 0
        self.duplicate_count = 0
        self.skip_count = 0
        self.progress_limit = 0
        self.progress = 0
        self.running = False
        self.invalid_list = []
        self.db_handler = injector.get_database_handler()
        # Tracks, per tracked username, the current run of consecutive already-known posts seen
        # in DOM order while ambient-browsing their profile -- see _match_and_queue_ambient_posts.
        self._ambient_known_streaks = {}
        # The url _trigger_scan_if_tracked_listing last triggered a scan for -- the injected
        # script's MutationObserver re-fires __dfrPostsFound on every batch of newly-rendered
        # posts, not once per page load (confirmed by reading its debounced scheduleScan/
        # pushNewPosts, reddit_source.py's _INJECTED_SCRIPT), so scrolling a listing manually
        # would otherwise queue a fresh full download of the same object on every batch. Only
        # triggers once per distinct url, the same way _dispatch_feed_exhausted's own
        # exhaustedUrl guards its report to once per url.
        self._last_scroll_trigger_url = None
        self.tray_icon_image = QIcon(
            QPixmap("Resources/Images/RedditDownloaderIcon.png").scaled(48, 48)
        )
        self.system_tray_icon = QSystemTrayIcon(icon=self.tray_icon_image)
        self.oauth = None

        # region Settings
        self.settings_manager = injector.get_settings_manager()

        geom = self.settings_manager.main_window_geom
        self.resize(geom["width"], geom["height"])
        if geom["x"] != 0 and geom["y"] != 0:
            self.move(geom["x"], geom["y"])
        # A saved state from before the user/subreddit lists became tabs has one size per pane for
        # three panes, and applying its first two entries leaves the output pane a sliver.
        splitter_state = self.settings_manager.horizontal_splitter_state
        if len(splitter_state) == self.horz_splitter.count():
            self.horz_splitter.setSizes(splitter_state)

        # [mine] feat(gui): download status panel embedded at the bottom of the main window
        self.download_status_panel = DownloadStatusDialog(lambda: download_runner)
        self.verticalLayout_4.addWidget(self.download_status_panel)

        # [mine] feat(gui): live content-discovery feed, given the tall splitter-resizable slot
        # output_list_view used to occupy -- a live feed benefits more from vertical room than
        # the log pane does. output_list_view moves down into the fixed-height area instead.
        self.content_feed_store = ContentFeedStore()
        self.content_feed_panel = ContentFeedPanel()
        self.verticalLayout_3.removeWidget(self.output_list_view)
        self.verticalLayout_3.addWidget(self.content_feed_panel)
        self.output_list_view.setMaximumHeight(200)
        self.verticalLayout_4.addWidget(self.output_list_view)

        # Without document mode the tab pane paints Windows' white tab-page background, which
        # reads as harsh next to every other panel's window gray.
        self.object_tab_widget.setDocumentMode(True)
        self.object_tab_widget.setCurrentIndex(
            SUBREDDIT_TAB_INDEX
            if self.settings_manager.download_radio_state == "SUBREDDIT"
            else USER_TAB_INDEX
        )
        # endregion

        self.queue = queue
        self.receiver = receiver
        self.download_runner = download_runner

        self.output_view_model = OutputViewModel()
        self.output_list_view.setModel(self.output_view_model)
        self.output_list_view.setItemDelegate(HyperlinkDelegate())
        self.link_cursor_handler = LinkCursorHandler(self.output_list_view)
        self.output_view_model.added.connect(self.scroll_output)

        # PRAW OAuth is disabled: Reddit revoked this app's client_id and now requires manual
        # review to register a replacement.
        # region Main Menu

        # region File Menu
        self.open_settings_menu_item.triggered.connect(self.open_settings_dialog)
        self.connect_reddit_account_menu_item.setText(
            "Connect Reddit Account (unavailable)"
        )
        self.connect_reddit_account_menu_item.setEnabled(False)
        self.open_data_directory_menu_item.triggered.connect(self.open_data_directory)
        self.minimize_to_tray_menu_item.triggered.connect(self.minimize_to_tray)
        self.exit_menu_item.triggered.connect(self.close)
        # endregion

        # region Lists Menu
        self.add_user_list_menu_item.triggered.connect(self.add_user_list)
        self.remove_user_list_menu_item.triggered.connect(self.remove_user_list)
        self.add_subreddit_list_menu_item.triggered.connect(self.add_subreddit_list)
        self.remove_subreddit_list_menu_item.triggered.connect(
            self.remove_subreddit_list
        )

        self.export_user_list_menu_item.triggered.connect(self.export_user_list)
        self.export_subreddit_list_menu_item.triggered.connect(
            self.export_subreddit_list
        )

        # [mine] feat(gui): mass follow-status bookkeeping for the current user list -- see
        # mark_list_followed/toggle_list_followed
        self.lists_menu.addSeparator()
        self._mark_list_followed_action = QAction("Mark All As Followed", self)
        self._mark_list_followed_action.triggered.connect(
            lambda: self.mark_list_followed(True)
        )
        self.lists_menu.addAction(self._mark_list_followed_action)
        self._mark_list_unfollowed_action = QAction("Mark All As Unfollowed", self)
        self._mark_list_unfollowed_action.triggered.connect(
            lambda: self.mark_list_followed(False)
        )
        self.lists_menu.addAction(self._mark_list_unfollowed_action)
        self._toggle_list_followed_action = QAction("Toggle Followed Status", self)
        self._toggle_list_followed_action.triggered.connect(self.toggle_list_followed)
        self.lists_menu.addAction(self._toggle_list_followed_action)
        # endregion

        # region Database Menu
        self.database_view_menu_item.triggered.connect(self.open_database_view_dialog)
        self.download_sessions_view_menu_item.triggered.connect(
            self.open_download_sessions_dialog
        )
        self.reddit_objects_view_menu_item.triggered.connect(
            self.open_reddit_objects_dialog
        )
        self.posts_view_menu_item.triggered.connect(self.open_posts_dialog)
        self.content_view_menu_item.triggered.connect(self.open_content_dialog)
        self.comments_view_menu_item.triggered.connect(self.open_comment_dialog)
        self.failed_extraction_view_menu_item.triggered.connect(
            self.open_failed_extraction_dialog
        )
        self.failed_download_view_menu_item.triggered.connect(
            self.open_failed_downloads_dialog
        )
        self.statistics_view_menu_item.triggered.connect(
            self.open_database_statistics_dialog
        )
        # endregion

        # region Download Menu
        self.download_user_list_menu_item.triggered.connect(self.download_user_list)
        self.download_subreddit_list_menu_item.triggered.connect(
            self.download_subreddit_list
        )
        self.download_user_list_constrained_menu_item.triggered.connect(
            self.download_user_list_constrained
        )
        self.run_unfinished_extractions_menu_item.triggered.connect(
            self.run_unextracted_only
        )
        self.run_unfinished_downloads_menu_item.triggered.connect(
            self.run_undownloaded_only
        )
        self.run_all_unfiinished_menu_item.triggered.connect(self.run_all_unfinished)
        self.menuDownload.aboutToShow.connect(self._update_unfinished_menu_counts)
        # [mine] feat(gui): "Download Posts..." menu item
        self._single_post_action = QAction("Download Posts...", self)
        self._single_post_action.triggered.connect(self.open_single_post_dialog)
        self.menuDownload.addAction(self._single_post_action)
        # [mine] feat(gui): "Slow Mode" menu item
        self.menuDownload.addSeparator()
        self._slow_mode_action = QAction("Slow Mode", self)
        self._slow_mode_action.setCheckable(True)
        self._slow_mode_action.setChecked(self.settings_manager.slow_mode)
        self._slow_mode_action.toggled.connect(self.toggle_slow_mode)
        self.menuDownload.addAction(self._slow_mode_action)
        # endregion

        # region View Menu
        # A menu item rather than an in-layout checkbox: a checkbox would sit in frame, visibly
        # checked, in the screenshots this mode exists to clean.
        self.view_menu = QMenu("View", self)
        self.menubar.insertMenu(self.help_menu.menuAction(), self.view_menu)
        self._screenshot_mode_action = QAction("Screenshot Mode", self)
        self._screenshot_mode_action.setCheckable(True)
        self._screenshot_mode_action.toggled.connect(self.toggle_screenshot_mode)
        self.view_menu.addAction(self._screenshot_mode_action)
        self._relative_time_action = QAction("Relative Time", self)
        self._relative_time_action.setCheckable(True)
        self._relative_time_action.setChecked(
            self.settings_manager.relative_time_display
        )
        self._relative_time_action.toggled.connect(self.toggle_relative_time_display)
        self.view_menu.addAction(self._relative_time_action)
        # endregion

        # region Help Menu
        self.imgur_credit_dialog_menu_item.triggered.connect(
            self.display_imgur_client_information
        )
        self.user_manual_menu_item.triggered.connect(self.open_user_manual)
        self.user_manual_menu_item.setDisabled(
            True
        )  # TODO: enable after online user manual is created
        self.ffmpeg_requirement_dialog_menu_item.triggered.connect(
            self.display_ffmpeg_info_dialog
        )
        self.command_line_options_menu_item.triggered.connect(
            self.output_command_line_options
        )
        self.check_for_updates_menu_item.triggered.connect(
            lambda: self.check_for_updates(True)
        )
        self.about_menu_item.triggered.connect(self.display_about_dialog)
        # endregion

        # endregion

        self.user_list_model = RedditObjectListModel("USER")
        self.user_list_model.reddit_object_added.connect(
            self.check_new_object_for_download
        )
        self.user_list_model.existing_object_added.connect(
            self.check_existing_object_for_download
        )
        self.user_list_model.new_object_in_list.connect(
            lambda x: self.scroll_to_new(x, "USER")
        )
        self.user_list_model.count_change.connect(
            lambda x: self.object_tab_widget.setTabText(USER_TAB_INDEX, f"Users ({x})")
        )
        self.user_list_view.setModel(self.user_list_model)
        self.user_list_view.sortByColumn(
            self.settings_manager.user_list_sort_column,
            Qt.SortOrder.DescendingOrder
            if self.settings_manager.user_list_sort_desc
            else Qt.SortOrder.AscendingOrder,
        )
        self.subreddit_list_model = RedditObjectListModel("SUBREDDIT")
        self.subreddit_list_model.reddit_object_added.connect(
            self.check_new_object_for_download
        )
        self.subreddit_list_model.existing_object_added.connect(
            self.check_existing_object_for_download
        )
        self.subreddit_list_model.new_object_in_list.connect(
            lambda x: self.scroll_to_new(x, "SUBREDDIT")
        )
        self.subreddit_list_model.count_change.connect(
            lambda x: self.object_tab_widget.setTabText(
                SUBREDDIT_TAB_INDEX, f"Subreddits ({x})"
            )
        )
        self.subreddit_list_view.setModel(self.subreddit_list_model)
        self.subreddit_list_view.sortByColumn(
            self.settings_manager.subreddit_list_sort_column,
            Qt.SortOrder.DescendingOrder
            if self.settings_manager.subreddit_list_sort_desc
            else Qt.SortOrder.AscendingOrder,
        )

        for view, model, column_order, hidden_columns in (
            (
                self.user_list_view,
                self.user_list_model,
                self.settings_manager.user_list_column_order,
                self.settings_manager.user_list_hidden_columns,
            ),
            (
                self.subreddit_list_view,
                self.subreddit_list_model,
                self.settings_manager.subreddit_list_column_order,
                self.settings_manager.subreddit_list_hidden_columns,
            ),
        ):
            header = view.horizontalHeader()
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            view.setItemDelegateForColumn(0, FollowBadgeDelegate(view))
            for column in range(1, model.columnCount()):
                header.setSectionResizeMode(
                    column, QHeaderView.ResizeMode.ResizeToContents
                )
            header.setSectionsMovable(True)
            if sorted(column_order) == list(range(model.columnCount())):
                for visual_index, logical_index in enumerate(column_order):
                    header.moveSection(header.visualIndex(logical_index), visual_index)
            columns = list(RedditObjectListModel.columns)
            for name in hidden_columns:
                if name in columns:
                    header.setSectionHidden(columns.index(name), True)

        self.setup_expected_new_refresh_button()
        self.setup_column_toggle_button()
        self.setup_column_context_menu()

        self.load_state()

        self.user_list_search_edit.setClearButtonEnabled(True)
        self.user_list_search_edit.textChanged.connect(
            lambda text: self.user_list_model.search_list(text)
        )
        self.subreddit_list_search_edit.setClearButtonEnabled(True)
        self.subreddit_list_search_edit.textChanged.connect(
            lambda text: self.subreddit_list_model.search_list(text)
        )

        self.download_button.setText(f"Download ({const.BULK_DOWNLOAD_LIMIT})")
        self.download_button.clicked.connect(self.run_full_download)
        self.soft_stop_download_button.clicked.connect(lambda: self.request_stop(False))
        self.terminate_download_button.clicked.connect(lambda: self.request_stop(True))
        self.stop_download_signal.connect(self.download_runner.stop_download)
        self.soft_stop_button_text = self.soft_stop_download_button.text()
        self.download_runner.object_progress.connect(self.update_object_progress)
        self.download_runner.remove_invalid_object.connect(
            self.remove_invalid_reddit_object
        )
        self.download_runner.remove_forbidden_object.connect(
            self.remove_forbidden_reddit_object
        )
        self.download_runner.pool_idle.connect(self.finished_download_gui_shift)
        self.shift_download_buttons()

        self.ambient_matches_found.connect(self.start_ambient_download)
        self.scroll_eligible_navigation.connect(self.add_to_download)
        self.reddit_object_changed.connect(self.user_list_model.refresh_session)

        # No Remove button: removal lives in the list's context menu, where it can act on the
        # actual selection.
        self.add_user_button.clicked.connect(self.add_user)
        self.add_subreddit_button.clicked.connect(self.add_subreddit)

        self.user_lists_combo.activated.connect(self.change_user_list)
        self.subreddit_list_combo.activated.connect(self.change_subreddit_list)

        self.user_list_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.user_list_view.customContextMenuRequested.connect(
            lambda: self.reddit_object_list_context_menu("USER")
        )

        self.user_list_view.doubleClicked.connect(
            lambda: self.add_to_download(self.get_selected_users()[0].id)
        )
        self.user_list_view.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )

        self.user_lists_combo.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self.user_lists_combo.customContextMenuRequested.connect(
            self.user_list_combo_context_menu
        )

        self.subreddit_list_view.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self.subreddit_list_view.customContextMenuRequested.connect(
            lambda: self.reddit_object_list_context_menu("SUBREDDIT")
        )

        self.subreddit_list_view.doubleClicked.connect(
            lambda: self.add_to_download(self.get_selected_subreddits()[0].id)
        )
        self.subreddit_list_view.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )

        self.subreddit_list_combo.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self.subreddit_list_combo.customContextMenuRequested.connect(
            self.subreddit_list_combo_context_menu
        )

        self.output_list_view.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self.output_list_view.customContextMenuRequested.connect(
            self.output_context_menu
        )

        self.run_time = 0
        self.timer_widget = QWidget()
        self.timer_widget.setVisible(False)
        layout = QHBoxLayout()
        layout.setContentsMargins(11, 0, 11, 0)
        self.timer_widget.setLayout(layout)
        layout.addWidget(QLabel("Run Time: "))
        self.timer_label = QLabel("00:00:00")
        layout.addWidget(self.timer_label)

        self.statusbar.addPermanentWidget(self.timer_widget)
        self.stats_label = QLabel()
        self.statusbar.addPermanentWidget(self.stats_label)

        self.run_timer = QTimer(self)
        self.run_timer.timeout.connect(self.update_run_time)

        self.progress_bar = QProgressBar()
        self.statusbar.addPermanentWidget(self.progress_bar)
        self.progress_bar.setVisible(False)

        self.setup_system_tray_icon()

        self.check_ffmpeg()
        if self.settings_manager.update_notification_level != DO_NOT_NOTIFY_LEVEL:
            self.check_for_updates(False)

        # Ambient extraction: the browser pushes newly-seen posts to the app directly via a
        # Playwright binding (see reddit_source.py's injected script + pump loop) instead of
        # being polled -- register this window as the consumer of that push. main() starts the
        # browser only after the window exists, so no batch arrives before this registers.
        injector.get_reddit_source().set_on_posts_found(self.handle_ambient_posts)
        injector.get_reddit_source().set_on_profile_exhausted(
            self.handle_profile_exhausted
        )

        self.log_startup()

    def log_startup(self):
        self.logger.info(
            "Application started",
            extra={
                "dfr_version": __version__,
                "platform": platform.platform(),
            },
        )

    def setup_expected_new_refresh_button(self):
        """
        The Expected New scores are a snapshot rather than a live readout -- see
        RedditObjectListModel.refresh_expected_new_cache for why they must not be recomputed on
        the pool_idle path. This button is the only way to update them after the initial load.
        """
        for layout, model in (
            (self.horizontalLayout_4, self.user_list_model),
            (self.horizontalLayout_5, self.subreddit_list_model),
        ):
            button = QPushButton("Refresh")
            button.setToolTip("Recalculate Expected new posts")
            button.clicked.connect(model.refresh_expected_new)
            layout.addWidget(button)

    def setup_column_toggle_button(self):
        for layout, view in (
            (self.horizontalLayout_4, self.user_list_view),
            (self.horizontalLayout_5, self.subreddit_list_view),
        ):
            button = QToolButton()
            button.setArrowType(Qt.ArrowType.DownArrow)
            button.setToolTip("Choose columns")
            button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            header = view.horizontalHeader()
            menu = QMenu(button)
            actions = {}
            for column, title in enumerate(RedditObjectListModel.column_headers):
                if column == 0:
                    continue
                action = menu.addAction(title)
                action.setCheckable(True)
                action.setChecked(True)
                action.toggled.connect(
                    lambda checked, header=header, column=column: (
                        header.setSectionHidden(column, not checked)
                    )
                )
                actions[column] = action
            menu.aboutToShow.connect(
                lambda header=header, actions=actions: self.sync_column_toggle_actions(
                    header, actions
                )
            )
            button.setMenu(menu)
            layout.addWidget(button)

    def sync_column_toggle_actions(self, header, actions):
        for column, action in actions.items():
            action.setChecked(not header.isSectionHidden(column))

    def setup_column_context_menu(self):
        for view in (self.user_list_view, self.subreddit_list_view):
            header = view.horizontalHeader()
            header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            header.customContextMenuRequested.connect(
                lambda pos, header=header: self.show_column_context_menu(header, pos)
            )

    def show_column_context_menu(self, header, pos):
        column = header.logicalIndexAt(pos)
        if column <= 0:
            return
        title = RedditObjectListModel.column_headers[column]
        menu = QMenu(header)
        action = menu.addAction(f"Hide {title}")
        action.triggered.connect(lambda: header.setSectionHidden(column, True))
        menu.exec(header.mapToGlobal(pos))

    def scroll_output(self):
        """
        Scrolls the output to the bottom when a new output message is added and the scroll bar position is in the lower
        5th percentile of the view.
        """
        try:
            bar = self.output_list_view.verticalScrollBar()
            pos = bar.value()
            max_ = bar.maximum()
            if pos == max_ or ((pos / max_) * 100) >= 96:
                self.output_list_view.scrollToBottom()
        except ZeroDivisionError:
            pass

    def get_selected_single_user(self):
        """
        Returns a single user that is selected from the user list.  If multiple users are selected, this method returns
        the first user in the selection list.  Used for when only one selection is applicable to the function that
        item selection is being used for (ie: opening the settings dialog for a user)
        :return: A single user selected from the user list.
        """
        indices = self.user_list_view.selectionModel().selectedRows()
        if len(indices) <= 0:
            return None
        return self.user_list_model.data(indices[0], Qt.ItemDataRole.UserRole)

    def get_selected_users(self):
        indices = self.user_list_view.selectionModel().selectedRows()
        return [
            self.user_list_model.data(index, Qt.ItemDataRole.UserRole)
            for index in indices
        ]

    def get_selected_user_ids(self):
        return [x.id for x in self.get_selected_users()]

    def get_selected_single_subreddit(self):
        """See get_selected_single_user"""
        indices = self.subreddit_list_view.selectionModel().selectedRows()
        if len(indices) <= 0:
            return None
        return self.subreddit_list_model.data(indices[0], Qt.ItemDataRole.UserRole)

    def get_selected_subreddits(self):
        indices = self.subreddit_list_view.selectionModel().selectedRows()
        return [
            self.subreddit_list_model.data(index, Qt.ItemDataRole.UserRole)
            for index in indices
        ]

    def get_selected_subreddit_ids(self):
        return [x.id for x in self.get_selected_subreddits()]

    # region Context Menus
    def reddit_object_list_context_menu(self, object_type):
        menu = QMenu()
        try:
            if object_type == "USER":
                ros = self.get_selected_users()
            else:
                ros = self.get_selected_subreddits()
        except AttributeError:
            ros = []

        if object_type == "USER":
            ros = self.get_selected_users()
            add_command = self.add_user
            remove_command = self.remove_user
        else:
            ros = self.get_selected_subreddits()
            add_command = self.add_subreddit
            remove_command = self.remove_subreddit

        try:
            download_text = (
                f"Download {ros[0].name}"
                if len(ros) == 1
                else f"Download {len(ros)} {object_type.title()}s"
            )
        except IndexError:
            download_text = "Download"

        menu.addAction(
            "Open Download Folder",
            lambda: self.open_reddit_object_download_folder(ros[0]),
        )
        export_text = (
            f"Export {ros[0].name}"
            if len(ros) == 1
            else f"Export {len(ros)} {object_type.title()}s"
        )
        menu.addAction(export_text, lambda: self.export_reddit_objects(ros))
        menu.addSeparator()
        menu.addAction(
            "Post View",
            lambda: self.open_selected_reddit_object_dialog(ros[0].id, "POST"),
        )
        menu.addAction(
            "Content View",
            lambda: self.open_selected_reddit_object_dialog(ros[0].id, "CONTENT"),
        )
        menu.addSeparator()
        add_object = menu.addAction(f"Add {object_type.title()}", add_command)
        remove_text = (
            f"Remove {ros[0].name}"
            if len(ros) == 1
            else f"Remove {len(ros)} {object_type.title()}s"
        )
        menu.addAction(remove_text, remove_command)
        menu.addSeparator()
        self.move_reddit_object_menu_item(menu, ros, object_type, "MOVE")
        self.move_reddit_object_menu_item(menu, ros, object_type, "COPY")
        menu.addSeparator()
        delete_menu = menu.addMenu(f"Delete {object_type.title()}")
        delete_menu.addAction(
            f"Delete {object_type.title()}",
            lambda: self.delete_reddit_objects(ros, delete_files=False),
        )
        delete_menu.addAction(
            f"Delete {object_type.title()} with Files",
            lambda: self.delete_reddit_objects(ros, delete_files=True),
        )
        menu.addSeparator()
        menu.addAction(
            download_text, lambda: self.add_to_download(*[x.id for x in ros])
        )

        try:
            enabled = ros[0].download_enabled
        except IndexError:
            enabled = False
        disable_enable_download_option = True
        if all(x.download_enabled == enabled for x in ros):
            enabled_text = "Disable Download" if enabled else "Enable Download"
            if len(ros) > 0:
                disable_enable_download_option = False
        else:
            enabled_text = "Differing Download Enabled States"
        # ids captured now, not inside the lambda -- see follow_toggle below for why
        enable_download_ro_ids = [x.id for x in ros]
        enable_download_toggle = menu.addAction(
            enabled_text,
            lambda: self.toggle_download_enabled(enable_download_ro_ids),
        )

        menu.addAction(
            "Force Last Checked",
            lambda: self.force_mark_checked(enable_download_ro_ids),
        )

        # [mine] feat(gui): "Mark as Followed"/"Mark as Unfollowed" toggle -- active tracks whether
        # the dedicated downloader account follows this user; meaningless for subreddits, which
        # are never followed.
        follow_toggle = None
        if object_type == "USER":
            try:
                followed = ros[0].active
            except IndexError:
                followed = False
            disable_follow_toggle_option = True
            if all(x.active == followed for x in ros):
                follow_text = "Mark as Unfollowed" if followed else "Mark as Followed"
                if len(ros) > 0:
                    disable_follow_toggle_option = False
            else:
                follow_text = "Differing Followed States"
            # ids captured now, not inside the lambda -- ros can be detached by the time the menu
            # item is actually clicked (e.g. an ambient download's refresh_session() closing the
            # list model's session while the menu is open), and reading .id off a detached instance
            # would raise the same way ro.set_inactive() used to
            follow_ro_ids = [x.id for x in ros]
            follow_toggle = menu.addAction(
                follow_text, lambda: self.toggle_followed(follow_ro_ids)
            )
        for action in menu.actions():
            if action != add_object:
                action.setDisabled(len(ros) <= 0)
        enable_download_toggle.setDisabled(disable_enable_download_option)
        if follow_toggle is not None:
            follow_toggle.setDisabled(disable_follow_toggle_option)

        menu.exec(QCursor.pos())

    def toggle_download_enabled(self, ro_ids):
        # ro_ids, not RedditObject instances -- see toggle_followed for why.
        with self.db_handler.get_scoped_session() as session:
            for ro_id in ro_ids:
                ro = session.query(RedditObject).get(ro_id)
                if ro is None:
                    continue
                ro.download_enabled = not ro.download_enabled
            session.commit()
        self.refresh_list_models()

    def force_mark_checked(self, ro_ids):
        with self.db_handler.get_scoped_session() as session:
            for ro_id in ro_ids:
                ro = session.query(RedditObject).get(ro_id)
                if ro is None:
                    continue
                ro.set_date_last_download_utc(commit=False)
            session.commit()
        self.refresh_list_models()

    # [mine] feat(gui): pure bookkeeping toggle -- doesn't verify against reddit, just records
    # that you followed/unfollowed the user yourself
    def toggle_followed(self, ro_ids):
        # ro_ids, not RedditObject instances -- the list model's session may have been closed and
        # replaced (e.g. by an ambient download's refresh_session()) between menu build and click,
        # which would leave any RedditObject held from that point detached from a live session.
        with self.db_handler.get_scoped_session() as session:
            for ro_id in ro_ids:
                ro = session.query(RedditObject).get(ro_id)
                if ro is None:
                    continue
                if ro.active:
                    ro.set_inactive()
                else:
                    ro.set_active()
        self.user_list_model.refresh_session()

    def move_reddit_object_menu_item(
        self, main_menu, reddit_objects, ro_type, action_type
    ):
        try:
            if len(reddit_objects) > 1:
                text = f"{action_type.title()} {len(reddit_objects)} {ro_type.lower()}s to:"
            else:
                text = f"{action_type.title()} {reddit_objects[0].name if len(reddit_objects) else ''} to:"
            menu = main_menu.addMenu(text)
            current_list_model = (
                self.user_list_model if ro_type == "USER" else self.subreddit_list_model
            )
            current_list_id = (
                current_list_model.list.id
            )  # Throws attribute error when no list is available
            with self.db_handler.get_scoped_session() as session:
                lists = (
                    session.query(RedditObjectList)
                    .filter(RedditObjectList.list_type == ro_type)
                    .filter(RedditObjectList.id != current_list_id)
                )
            action = (
                self.move_reddit_objects
                if action_type == "MOVE"
                else self.copy_reddit_objects
            )
            for ro_list in lists:
                menu.addAction(
                    ro_list.name,
                    lambda new_list=ro_list: action(
                        [x.id for x in reddit_objects], current_list_id, new_list.id
                    ),
                )
            return menu
        except AttributeError:
            # In this case there is no available list
            return None

    def move_reddit_objects(self, reddit_object_ids, old_list_id, new_list_id):
        if self.settings_manager.ask_to_sync_moved_ro_settings:
            text = (
                "Would you like to sync the settings of the moved user/subreddit(s) to the settings defined for "
                "the list they are being moved to?"
            )
            sync, ask = message_dialogs.optional_question_dialog(
                self, "Sync Settings?", text, checkbox_text="Do not ask again"
            )
            self.settings_manager.ask_to_sync_moved_ro_settings = not ask
        else:
            sync = True
        with self.db_handler.get_scoped_update_session() as session:
            for ro_id in reddit_object_ids:
                session.query(ListAssociation).filter(
                    ListAssociation.reddit_object_id == ro_id
                ).filter(ListAssociation.reddit_object_list_id == old_list_id).delete()
                new_assoc = ListAssociation(
                    reddit_object_id=ro_id, reddit_object_list_id=new_list_id
                )
                session.add(new_assoc)
                if sync:
                    new_list = session.query(RedditObjectList).get(new_list_id)
                    reddit_object = session.query(RedditObject).get(ro_id)
                    new_list.sync_reddit_object_settings(reddit_object)
        self.refresh_list_models()

    def copy_reddit_objects(self, reddit_object_ids, old_list_model, new_list_id):
        with self.db_handler.get_scoped_update_session() as session:
            for ro_id in reddit_object_ids:
                new_assoc = ListAssociation(
                    reddit_object_id=ro_id, reddit_object_list_id=new_list_id
                )
                session.add(new_assoc)

    def user_list_combo_context_menu(self):
        menu = QMenu()
        menu.addAction("Add User List", self.add_user_list)
        remove = menu.addAction("Remove User List", self.remove_user_list)
        remove.setDisabled(self.user_lists_combo.currentText() == "")
        menu.addSeparator()
        settings = menu.addAction("List Settings", self.user_list_settings)
        settings.setDisabled(self.user_lists_combo.currentText() == "")
        menu.exec(QCursor.pos())

    # [mine] feat(gui): mass follow-status bookkeeping for an entire user list -- same pure
    # bookkeeping as toggle_followed, just applied to every row in the current list instead of
    # requiring one context-menu click per user. Reads from list.reddit_objects (the full
    # association), not the view model's reddit_objects -- the latter is whatever's currently
    # displayed and can be a search-filtered subset (see RedditObjectListModel.search_list),
    # which would make "Mark All" silently skip rows a search happened to hide.
    def mark_list_followed(self, followed):
        # AttributeError if no list is selected -- self.user_list_model.list.reddit_objects
        # raises on a None list, same guard pattern as user_list_settings/subreddit_list_settings.
        try:
            ro_ids = [x.id for x in self.user_list_model.list.reddit_objects]
        except AttributeError:
            return
        with self.db_handler.get_scoped_session() as session:
            for ro_id in ro_ids:
                ro = session.query(RedditObject).get(ro_id)
                if ro is None:
                    continue
                if followed:
                    ro.set_active()
                else:
                    ro.set_inactive()
        self.user_list_model.refresh_session()

    def toggle_list_followed(self):
        try:
            ro_ids = [x.id for x in self.user_list_model.list.reddit_objects]
        except AttributeError:
            return
        with self.db_handler.get_scoped_session() as session:
            for ro_id in ro_ids:
                ro = session.query(RedditObject).get(ro_id)
                if ro is None:
                    continue
                if ro.active:
                    ro.set_inactive()
                else:
                    ro.set_active()
        self.user_list_model.refresh_session()

    def subreddit_list_combo_context_menu(self):
        menu = QMenu()
        menu.addAction("Add Subreddit List", self.add_subreddit_list)
        remove = menu.addAction("Remove Subreddit List", self.remove_subreddit_list)
        remove.setDisabled(self.subreddit_list_combo.currentText() == "")
        menu.addSeparator()
        settings = menu.addAction("List Settings", self.subreddit_list_settings)
        settings.setDisabled(self.subreddit_list_combo.currentText() == "")
        menu.exec(QCursor.pos())

    def refresh_list_models(self):
        """
        Refreshes the user and subreddit lists from the database.  Should be called after settings changes to lists are
        made in other parts of the application.
        """
        self.user_list_model.refresh_session()
        self.subreddit_list_model.refresh_session()

    def output_context_menu(self):
        menu = QMenu()
        menu.addAction("Clear Output", lambda: self.output_view_model.clear())
        menu.addAction(
            "Output Settings", lambda: self.open_settings_dialog(open_display="Output")
        )
        menu.addAction("Open Log File", self.open_log_file)
        menu.exec(QCursor.pos())

    # endregion

    def user_list_settings(self):
        try:
            self.open_settings_dialog(
                open_display="Download Defaults",
                open_list_id=self.user_list_model.list.id,
            )
        except AttributeError:
            pass

    def subreddit_list_settings(self):
        try:
            self.open_settings_dialog(
                open_display="Download Defaults",
                open_list_id=self.subreddit_list_model.list.id,
            )
        except AttributeError:
            pass

    def open_reddit_object_download_folder(self, reddit_object: RedditObject):
        general_utils.open_reddit_object_download_folder(reddit_object, self)

    def open_single_post_dialog(self):
        # [mine] feat(gui): prompt for post URLs (one per line) and start a download
        clipboard_text = QApplication.clipboard().text()
        prefill = clipboard_text if "reddit.com" in clipboard_text else ""
        text, ok = QInputDialog.getMultiLineText(
            self, "Download Posts", "Post URLs (one per line):", prefill
        )
        if ok:
            urls = [line.strip() for line in text.splitlines() if line.strip()]
            if urls:
                self.run(None, None, single_submission_urls=urls)

    def run_full_download(self):
        run_unextracted = (
            self.settings_manager.finish_incomplete_extractions_at_session_start
        )
        run_undownloaded = (
            self.settings_manager.finish_incomplete_downloads_at_session_start
        )
        kwargs = {
            "run_unextracted": run_unextracted,
            "run_undownloaded": run_undownloaded,
        }
        if self.object_tab_widget.currentIndex() == SUBREDDIT_TAB_INDEX:
            self.download_subreddit_list(**kwargs)
        elif CONSTRAIN_USERS_TO_SUBREDDIT_LIST:
            self.download_user_list_constrained(**kwargs)
        else:
            self.download_user_list(**kwargs)

    def download_user_list(self, **kwargs):
        user_id_list = self.user_list_model.get_id_list()
        self.run(user_id_list, None, **kwargs)

    def download_subreddit_list(self, **kwargs):
        sub_id_list = self.subreddit_list_model.get_id_list()
        self.run(None, sub_id_list, **kwargs)

    def download_user_list_constrained(self, **kwargs):
        user_id_list = self.user_list_model.get_id_list()
        sub_id_list = self.subreddit_list_model.get_id_list()
        self.run(user_id_list, sub_id_list, **kwargs)

    def run_all_unfinished(self, *, post_id_list=None, content_id_list=None):
        self.run(
            None,
            None,
            run_new=False,
            run_unextracted=True,
            run_undownloaded=True,
            unextracted_id_list=post_id_list,
            undownloaded_id_list=content_id_list,
        )

    def run_unextracted_only(self, *, id_list=None):
        self.run(
            None, None, run_new=False, run_unextracted=True, unextracted_id_list=id_list
        )

    def run_undownloaded_only(self, *, id_list=None):
        self.run(
            None,
            None,
            run_new=False,
            run_undownloaded=True,
            undownloaded_id_list=id_list,
        )

    def _update_unfinished_menu_counts(self):
        try:
            with injector.get_database_handler().get_scoped_session() as session:
                unextracted = (
                    session.query(func.count(Post.id))
                    .filter(Post.extracted == False)
                    .filter(Post.retry_attempts <= 3)
                    .filter(
                        or_(
                            Post.extraction_error == None,
                            Post.extraction_error.notin_(PERMANENT_ERRORS),
                        )
                    )
                    .scalar()
                )
                undownloaded = (
                    session.query(func.count(Content.id))
                    .filter(Content.downloaded == False)
                    .filter(Content.retry_attempts <= 3)
                    .filter(
                        or_(
                            Content.download_error == None,
                            Content.download_error.notin_(PERMANENT_ERRORS),
                        )
                    )
                    .scalar()
                )
            self.run_unfinished_extractions_menu_item.setText(
                f"Run Unfinished Extractions ({unextracted:,})"
            )
            self.run_unfinished_downloads_menu_item.setText(
                f"Run Unfinished Downloads ({undownloaded:,})"
            )
            self.run_all_unfiinished_menu_item.setText(
                f"Run All Unfinished ({unextracted + undownloaded:,})"
            )
        except Exception:
            self.logger.debug("Failed to update unfinished menu counts", exc_info=True)

    def run(self, user_id_list, sub_id_list, reddit_object_id_list=None, **kwargs):
        if not self.running:
            self.started_download_gui_shift()
        params = dict(
            user_id_list=user_id_list,
            subreddit_id_list=sub_id_list,
            reddit_object_id_list=reddit_object_id_list,
            **kwargs,
        )
        self.download_runner.request_download.emit(params)
        # Diagnostic: logged bare before, so two requests firing seconds apart (e.g. one from
        # "Add User"'s download-on-add, one from a session-start resume) were indistinguishable
        # -- log what each one actually targets.
        self.logger.info(
            "Download requested",
            extra={
                "user_id_list": user_id_list,
                "subreddit_id_list": sub_id_list,
                "reddit_object_id_list": reddit_object_id_list,
                "kwargs": {k: v for k, v in kwargs.items() if k != "submissions"},
            },
        )

    def request_stop(self, hard_stop):
        """
        Flips download_runner.stop_requested directly, from this (GUI) thread, before also
        emitting stop_download_signal for the rest of stop_download's bookkeeping (message,
        session cancellation). The direct set is what actually matters for responsiveness: a
        paced bulk run can occupy the runner's own thread in a plain Python loop for minutes, and
        stop_download() itself only runs there via a queued cross-thread signal that can't be
        dispatched until that loop returns -- see continue_run's docstring in DownloadRunner.
        """
        self.download_runner.stop_requested.set()
        self.stop_download_signal.emit(hard_stop)

    def add_to_download(self, *args: int):
        """
        Queues a list of reddit object id's for download -- the standing runner's queues are
        always open, so this is just a run() with reddit_object_id_list, whether or not something
        else is already downloading.
        :param args: Reddit object id's that are to be downloaded
        """
        self.run(user_id_list=None, sub_id_list=None, reddit_object_id_list=args)

    def toggle_screenshot_mode(self, enabled):
        get_anonymizer().set_enabled(enabled)
        self.user_list_model.refresh()
        self.subreddit_list_model.refresh()
        self.output_view_model.refresh()
        self.content_feed_panel.refresh()
        self.download_status_panel.refresh()

    def toggle_relative_time_display(self, enabled):
        self.settings_manager.relative_time_display = enabled

    def toggle_slow_mode(self, enabled):
        self.settings_manager.slow_mode = enabled
        self.user_list_model.refresh()
        self.subreddit_list_model.refresh()

    def handle_message(self, message):
        self.output_view_model.handle_message(message)

    def handle_content_found(self, message):
        if message.message_type == MessageType.CONTENT_SKIPPED:
            self.content_feed_panel.mark_skipped(message.payload)
            self.skip_count += 1
            self.update_status_bar()
        elif message.message_type == MessageType.SCROLL_STATUS:
            self.content_feed_panel.add_status(message.payload.text)
        elif self.content_feed_store.add(message.payload):
            self.content_feed_panel.add_entry(message.payload)

    # [mine] feat(gui): GUI-thread write for BrowserRedditSource's follow-state detection --
    # must not write active directly from the response-handler thread (see
    # PLAN_follow_status_sync.md's "Known pitfall" section), hence routing through the Message
    # queue like content_found instead of writing straight to the DB from core.
    def handle_follow_state_changed(self, message):
        payload = message.payload
        with self.db_handler.get_scoped_session() as session:
            ro = session.query(User).filter(User.name == payload.username).one_or_none()
            if ro is None:
                return
            if payload.followed:
                ro.set_active()
            else:
                ro.set_inactive()
        self.user_list_model.refresh_session()

    def handle_progress(self, message):
        """
        Handles non-text style messages that it receives from the message receiver.  Decides what to update on the main
        window based on the type of message received as well as the priority of that message.
        :param message: The message sent from some part of the application to update the main window UI.
        """
        if message.message_type == MessageType.POTENTIAL_PROGRESS:
            if message.priority != MessagePriority.ERROR:
                self.extend_progress()
            else:
                self.extend_progress(forward=False)
        elif message.message_type == MessageType.ACTUAL_PROGRESS:
            self.update_progress()
        elif message.message_type == MessageType.POTENTIAL_COUNT:
            self.extend_progress()
            self.potential_downloads += 1
            self.update_status_bar()
        elif message.message_type == MessageType.ACTUAL_COUNT:
            self.update_progress()
            self.downloaded += 1
            self.update_status_bar()
        elif message.message_type == MessageType.DUPLICATE_COUNT:
            self.duplicate_count += 1
            self.update_status_bar()
        else:
            self.logger.warning(
                "Received unexpected non-text message type on handle_progress",
                extra={"message_type": message.message_type},
            )

    def update_status_bar(self):
        new = self.downloaded - self.duplicate_count
        self.stats_label.setText(
            f"Found: {self.potential_downloads}  ·  New: {new}  ·  Dup: {self.duplicate_count}  ·  Skip: {self.skip_count}"
        )

    def init_progress_bar(self):
        self.progress_limit = 0
        self.progress = 0
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(True)

    def extend_progress(self, forward=True):
        if forward:
            self.progress_limit += 1
        else:
            self.progress_limit -= 1
        self.progress_bar.setMaximum(self.progress_limit)

    def update_progress(self):
        self.progress += 1
        self.progress_bar.setValue(self.progress)

    def add_user_list(self, *, list_name=None):
        if list_name is None:
            list_name = self.get_list_name("USER")
        if list_name is not None:
            if list_name != "":
                added = self.user_list_model.add_new_list(list_name, "USER")
                if added:
                    self.user_lists_combo.addItem(list_name)
                    self.user_lists_combo.setCurrentText(list_name)
                else:
                    text = f'A user list already exists with the name "{list_name}"'
                    message_dialogs.generic_message(
                        self, title="List Name Exists", text=text
                    )
            else:
                self.logger.warning(
                    "Unable to add user list", extra={"invalid_name": list_name}
                )
                message_dialogs.not_valid_name(self, list_name)

    def get_list_name(self, object_type):
        """
        Opens a dialog for the user to enter a name for a new user or subreddit list.  The dialog text is altered
        depending on the list type string that is provided.
        :param object_type: The type of object that the list will hold.
        """
        list_name, ok = QInputDialog.getText(
            self,
            f"New {object_type.capitalize()} List Dialog",
            f"Enter the new {object_type.lower()} list:",
        )
        if ok and list_name is not None and list_name != "":
            return list_name
        return None

    def remove_user_list(self):
        try:
            if self.verify_remove_list("user"):
                current_user_list = self.user_lists_combo.currentText()
                list_size = self.user_list_model.rowCount()
                self.user_list_model.delete_current_list()
                self.user_lists_combo.removeItem(self.user_lists_combo.currentIndex())
                if self.user_lists_combo.currentText() != "":
                    self.user_list_model.set_list(self.user_lists_combo.currentText())
                    self.user_list_model.sort_list()
                self.logger.info(
                    "User list removed",
                    extra={
                        "list_name": current_user_list,
                        "previous_list_size": list_size,
                    },
                )
        except KeyError:
            self.logger.warning(
                "Unable to remove user list: No user list available to remove",
                exc_info=True,
            )
            message_dialogs.no_user_list(self)

    def change_user_list(self):
        """Changes the user list model based on the user_list_combo"""
        new_list_name = self.user_lists_combo.currentText()
        self.user_list_model.set_list(new_list_name)
        self.user_list_model.sort_list()
        self.logger.info("User list changed to: %s", new_list_name)

    def export_user_list(self):
        wizard = ExportWizard(
            self.user_list_model.list,
            RedditObjectList,
            self.user_list_model.name,
            parent=self,
        )
        wizard.exec()

    def export_reddit_objects(self, ro_list):
        wizard = ExportWizard(ro_list, RedditObject, None, parent=self)
        wizard.exec()

    def add_subreddit_list(self, *, list_name=None):
        if list_name is None:
            list_name = self.get_list_name("SUBREDDIT")
        if list_name is not None:
            if list_name != "":
                added = self.subreddit_list_model.add_new_list(list_name, "SUBREDDIT")
                if added:
                    self.subreddit_list_combo.addItem(list_name)
                    self.subreddit_list_combo.setCurrentText(list_name)
                else:
                    text = (
                        f'A subreddit list already exists with the name "{list_name}"'
                    )
                    message_dialogs.generic_message(
                        self, title="List Name Exists", text=text
                    )
            else:
                self.logger.warning(
                    "Unable to add subreddit list", extra={"invalid_name": list_name}
                )
                message_dialogs.not_valid_name(self, list_name)

    def remove_subreddit_list(self):
        try:
            if self.verify_remove_list("subreddit"):
                current_sub_list = self.subreddit_list_combo.currentText()
                list_size = self.subreddit_list_model.rowCount()
                self.subreddit_list_model.delete_current_list()
                self.subreddit_list_combo.removeItem(
                    self.subreddit_list_combo.currentIndex()
                )
                if self.subreddit_list_combo.currentText() != "":
                    self.subreddit_list_model.set_list(
                        self.subreddit_list_combo.currentText()
                    )
                    self.subreddit_list_model.sort_list()
                self.logger.info(
                    "Subreddit list removed",
                    extra={
                        "list_name": current_sub_list,
                        "previous_list_size": list_size,
                    },
                )
        except KeyError:
            self.logger.warning(
                "Unable to remove subreddit list: No list to remove", exc_info=True
            )
            message_dialogs.no_subreddit_list(self)

    def verify_remove_list(self, list_type):
        """
        Checks the settings manager to see if the user should be asked before removing a reddit object list.  If the
        user should not be asked, True is returned.  Otherwise the users answer is returned.
        :param list_type: The type of list that is to be removed.
        :return: True if the list should be removed, False if not.
        """
        if self.settings_manager.remove_reddit_object_list_warning:
            remove, warn = message_dialogs.remove_list(self, list_type)
            self.settings_manager.remove_reddit_object_list_warning = not warn
            return remove
        return True

    def change_subreddit_list(self):
        new_list_name = self.subreddit_list_combo.currentText()
        self.subreddit_list_model.set_list(new_list_name)
        self.subreddit_list_model.sort_list()

    def export_subreddit_list(self):
        wizard = ExportWizard(
            self.subreddit_list_model.reddit_objects,
            RedditObjectList,
            self.subreddit_list_model.name,
            parent=self,
        )
        wizard.exec()

    def add_user(self):
        if self.user_list_model.list is None:
            self.add_user_list(list_name="Default")
        dialog = AddRedditObjectDialog(self.user_list_model, self)
        dialog.exec()

    def remove_user(self):
        """
        Gets the currently selected index from the user list and the current user list model and calls a method to
        remove the object at the current index
        """
        self.remove_reddit_object(self.get_selected_users(), self.user_list_model)

    def remove_reddit_object(self, reddit_objects, list_model):
        """
        Removes the supplied reddit object from the supplied list_model.
        :param reddit_objects: A list of reddit objects to be removed.
        :param list_model: The list model that the reddit object is to be removed from.
        :type reddit_objects: list
        :type list_model: ListModel
        """
        try:
            remove = True
            if self.settings_manager.remove_reddit_object_warning:
                remove, warn = message_dialogs.remove_reddit_objects(
                    self, reddit_objects
                )
                self.settings_manager.remove_reddit_object_warning = not warn
            if remove:
                list_model.remove_reddit_objects(*reddit_objects)
        except KeyError, AttributeError:
            self.logger.warning(
                "Remove reddit object failed: No object selected", exc_info=True
            )
            message_dialogs.no_reddit_object_selected(self, list_model.list_type)

    def remove_invalid_reddit_object(self, reddit_object_id):
        """
        Handles removing the supplied reddit object if the downloader finds that the reddit object is not valid.  This
        method also renames the download folder.
        :param reddit_object_id: The id of the reddit object (User or Subreddit) that is invalid and is to be removed.
        :type reddit_object_id: int
        """
        with self.db_handler.get_scoped_update_session() as session:
            reddit_object = session.query(RedditObject).get(reddit_object_id)
            if reddit_object is None:
                return
            self.invalid_list.append(
                InvalidObject(reddit_object.name, reddit_object.id, "deleted")
            )

    def remove_forbidden_reddit_object(self, reddit_object_id):
        """
        Handles removing the supplied reddit object if access to the object is forbidden (ie: a private subreddit).
        This method will not rename the download folder.
        :param reddit_object_id: The id of the reddit object to which access if forbidden.
        :type reddit_object_id: int
        """
        with self.db_handler.get_scoped_update_session() as session:
            reddit_object = session.query(RedditObject).get(reddit_object_id)
            if reddit_object is None:
                return
            self.invalid_list.append(
                InvalidObject(reddit_object.name, reddit_object.id, "suspended/banned")
            )

    def remove_problem_reddit_object(self, reddit_object_id, rename, reason):
        """
        Handles the actual removal of the supplied reddit object from the list that it is found in.
        :param reddit_object_id: The id of the reddit object that is to be removed.
        :param rename: True if the objects download folder is to be renamed.
        :param reason: The reason that the object is being removed.  Used for logging purposes.
        :type reddit_object_id: int
        :type rename: bool
        :type reason: str
        """
        with self.db_handler.get_scoped_update_session() as session:
            reddit_object = session.query(RedditObject).get(reddit_object_id)
            if reddit_object is None:
                return
            session.query(ListAssociation).filter(
                ListAssociation.reddit_object_id == reddit_object_id
            ).delete()
            rename_message = "Not Attempted"
            if rename:
                path = general_utils.get_reddit_object_download_folder(reddit_object)
                if not general_utils.rename_invalid_directory(path):
                    rename_message = "Failed"
                    message_dialogs.failed_to_rename_error(self, reddit_object.name)
                else:
                    rename_message = "Success"
            self.logger.info(
                "Invalid reddit object removed",
                extra={
                    "object_name": reddit_object.name,
                    "folder_rename": rename_message,
                    "removal_reason": reason,
                },
            )
        self.refresh_list_models()

    def delete_reddit_objects(self, reddit_objects, delete_files):
        if len(reddit_objects) == 1:
            count_text = (
                f'{reddit_objects[0].object_type.lower()} "{reddit_objects[0].name}"'
            )
        else:
            count_text = (
                f"{len(reddit_objects)} {reddit_objects[0].object_type.lower()}s"
            )
        text = (
            f"Are you sure you want to permanently delete {count_text} from the database?\n"
            f"This action cannot be undone."
        )
        remove = message_dialogs.warning_question_dialog(
            self, f"Delete {count_text}?", text
        )
        if remove:
            list_model = (
                self.user_list_model
                if reddit_objects[0].object_type == "USER"
                else self.subreddit_list_model
            )
            list_name = list_model.close_session()
            for reddit_object in reddit_objects:
                try:
                    ModelManger.delete_reddit_object(
                        reddit_object, delete_files=delete_files
                    )
                except:
                    self.logger.exception(
                        "Failed to delete reddit object",
                        extra={"reddit_object": reddit_object.name},
                    )
            list_model.open_session(list_name=list_name)

    def add_subreddit(self):
        if self.subreddit_list_model.list is None:
            self.add_subreddit_list(list_name="Default")
        add_sub_dialog = AddRedditObjectDialog(self.subreddit_list_model, self)
        add_sub_dialog.exec()

    def remove_subreddit(self):
        """
        Gets the currently selected index from the subreddit list and the current subreddit list model and calls a
        method to remove the object at the current index
        """
        self.remove_reddit_object(
            self.get_selected_subreddits(), self.subreddit_list_model
        )

    def check_existing_object_for_download(self, existing_tuple: tuple):
        """
        Called when existing names are added to a list.  Takes a tuple containing the list type, list of existing id's,
        and a list of existing names.  If the global settings indicate to download reddit objects on add, a prompt asks
        the user if they wish to download the existing users, and their response is handled appropriately.
        :param existing_tuple: A tuple: (reddit_object_type, reddit_object_id_list, reddit_object_name_list).
        """
        if self.settings_manager.download_on_add:
            ro_type, id_list, name_list = existing_tuple
            dialog = ExistingRedditObjectAddDialog(ro_type, *name_list)
            rep = dialog.exec()
            if rep:
                self.add_to_download(*id_list)

    def check_new_object_for_download(self, reddit_object_id):
        if self.settings_manager.download_on_add:
            self.add_to_download(reddit_object_id)

    def scroll_to_new(self, index, list_type):
        """
        If specified in the settings manager to do so, the list view of the supplied list type will scroll to the
        reddit object which was most recently added.
        :param index: The index in the reddit object list of the most recent object.
        :param list_type: The type of list to which a reddit object was added.  Used to decide which view should scroll.
        """
        if self.settings_manager.scroll_to_last_added:
            if list_type == "USER":
                view = self.user_list_view
                index = self.user_list_model.createIndex(index, 0)
            else:
                view = self.subreddit_list_view
                index = self.subreddit_list_model.createIndex(index, 0)
            view.scrollTo(index)

    def display_database_dialog(self, **kwargs):
        """
        Creates the database dialog instance with the supplied kwargs, connects the appropriate signals, and returns the
        dialog to be used by the caller.
        """
        database_dialog = DatabaseDialog(**kwargs)
        database_dialog.show()

    def open_database_view_dialog(self):
        kwargs = {
            "filters": self.settings_manager.database_view_default_filters[
                "Database View"
            ]
        }
        self.display_database_dialog(save_settings=True, **kwargs)

    def open_download_sessions_dialog(self):
        kwargs = {
            "focus_model": "DOWNLOAD_SESSION",
            "download_session_sort": "start_time",
            "download_session_desc": True,
            "filters": self.settings_manager.database_view_default_filters[
                "Download Session View"
            ],
        }
        self.display_database_dialog(**kwargs)

    def open_reddit_objects_dialog(self):
        kwargs = {
            "focus_model": "REDDIT_OBJECT",
            "reddit_object_sort": "name",
            "visible_models": ["REDDIT_OBJECT"],
            "filters": self.settings_manager.database_view_default_filters[
                "Reddit Object View"
            ],
        }
        self.display_database_dialog(**kwargs)

    def open_posts_dialog(self):
        kwargs = {
            "focus_model": "POST",
            "reddit_object_sort": "title",
            "visible_models": ["POST"],
            "filters": self.settings_manager.database_view_default_filters["Post View"],
        }
        self.display_database_dialog(**kwargs)

    def open_content_dialog(self):
        kwargs = {
            "focus_model": "CONTENT",
            "reddit_object_sort": "title",
            "visible_models": ["CONTENT"],
            "filters": self.settings_manager.database_view_default_filters[
                "Content View"
            ],
        }
        self.display_database_dialog(**kwargs)

    def open_comment_dialog(self):
        kwargs = {
            "focus_model": "COMMENT",
            "reddit_object_sort": "post_title",
            "visible_models": ["COMMENT"],
            "filters": self.settings_manager.database_view_default_filters[
                "Comment View"
            ],
        }
        self.display_database_dialog(**kwargs)

    def open_failed_extraction_dialog(self):
        kwargs = {
            "focus_model": "POST",
            "download_session_sort": "start_time",
            "download_session_desc": True,
            "post_sort": "title",
            "visible_models": ["DOWNLOAD_SESSION", "POST"],
            "filters": [
                {
                    "model": "POST",
                    "field": "extracted",
                    "operator": "eq",
                    "value": False,
                },
            ],
        }
        kwargs["filters"].extend(
            self.settings_manager.database_view_default_filters["Failed Extract View"]
        )
        self.display_database_dialog(**kwargs)

    def open_failed_downloads_dialog(self):
        kwargs = {
            "focus_model": "CONTENT",
            "download_session_sort": "start_time",
            "download_session_desc": True,
            "content_sort": "title",
            "visible_models": ["DOWNLOAD_SESSION", "CONTENT"],
            "filters": [
                {
                    "model": "CONTENT",
                    "field": "downloaded",
                    "operator": "eq",
                    "value": False,
                }
            ],
        }
        kwargs["filters"].extend(
            self.settings_manager.database_view_default_filters["Failed Downloads View"]
        )
        self.display_database_dialog(**kwargs)

    def open_selected_reddit_object_dialog(self, selected_id, secondary_view):
        kwargs = {
            "focus_model": "REDDIT_OBJECT",
            "selected_model_id": selected_id,
            "reddit_object_sort": "name",
            "visible_models": ["REDDIT_OBJECT", secondary_view],
            "filters": self.settings_manager.database_view_default_filters[
                "Reddit Object View"
            ],
        }
        self.display_database_dialog(**kwargs)

    # Ambient extraction: invoked directly by BrowserRedditSource's push callback (see
    # reddit_source.py) whenever the browser reports newly-seen posts -- runs on the local
    # ambient HTTP server's own request-handling thread, not the GUI thread, so it only touches
    # the DB and emits a Qt signal (safe cross-thread; Qt queues the connection automatically)
    # rather than touching any widget directly. Matches against the tracked+download_enabled
    # list and queues matches for download onto the same standing self.download_runner as
    # explicit downloads.
    def handle_ambient_posts(self, posts, page_owner, url):
        try:
            self._match_and_queue_ambient_posts(posts, page_owner)
            self._trigger_scan_if_tracked_listing(url)
        except Exception:
            self.logger.exception("Ambient extraction failed")

    # A scroll-eligible listing (classify_listing_url) renders <shreddit-post> elements by
    # definition, so this fires on that exact navigation whether the person clicked Download or
    # typed/clicked the url into the shared tab themselves -- the only case this doesn't cover is
    # a genuinely empty listing (classify_listing_url never gets a chance to run, since
    # reddit_source._dispatch_posts_found returns early with zero posts), but that's moot: an
    # empty listing already confirms its own coverage via handle_profile_exhausted, independent
    # of scanning. See "Ambient downloader" in docs/ARCHITECTURE.md.
    def _trigger_scan_if_tracked_listing(self, url):
        if url == self._last_scroll_trigger_url:
            return
        classified = classify_listing_url(url)
        if classified is None:
            return
        name, object_type = classified
        model = User if object_type == "USER" else Subreddit
        with self.db_handler.get_scoped_session() as session:
            reddit_object = (
                session.query(model)
                .filter(
                    func.lower(model.name) == name.lower(),
                    model.significant == True,
                    model.download_enabled == True,
                )
                .first()
            )
            if reddit_object is not None:
                self._last_scroll_trigger_url = url
                self.scroll_eligible_navigation.emit(reddit_object.id)

    def _match_and_queue_ambient_posts(self, posts, page_owner):
        authors = {post.author.lower() for post in posts}
        subreddits = {post.subreddit.lower() for post in posts}
        with self.db_handler.get_scoped_session() as session:
            tracked_authors = {
                name
                for (name,) in session.query(func.lower(User.name)).filter(
                    User.significant == True,
                    User.download_enabled == True,
                    func.lower(User.name).in_(authors),
                )
            }
            tracked_subreddits = {
                name
                for (name,) in session.query(func.lower(Subreddit.name)).filter(
                    Subreddit.significant == True,
                    Subreddit.download_enabled == True,
                    func.lower(Subreddit.name).in_(subreddits),
                )
            }
        matches = [
            post
            for post in posts
            if post.author.lower() in tracked_authors
            or post.subreddit.lower() in tracked_subreddits
        ]
        if matches:
            self.ambient_matches_found.emit(matches)

        # A user's own profile page (page_owner set, via _PROFILE_URL_RE in reddit_source.py)
        # only ever renders that user's own posts -- reaching a run of already-downloaded posts
        # in DOM order is the same "reached previously-covered content" signal the explicit
        # download's scroll loop uses via its `since` checkpoint
        # (BrowserRedditSource._scroll_and_collect), just arriving from organic browsing instead
        # of a driven loop.
        # A run rather than a single hit: pinned posts can put old, already-downloaded content
        # ahead of a large undiscovered backlog, so one known post proves nothing about what's
        # below it. self._ambient_known_streaks carries the run length across separate pushes for
        # the same profile (the primer, then whatever the MutationObserver reports as the user
        # keeps scrolling); it self-corrects on the next unknown post regardless of stale state
        # from a previous visit.
        if page_owner and posts:
            with self.db_handler.get_scoped_session() as session:
                user = (
                    session.query(User)
                    .filter(
                        func.lower(User.name) == page_owner.lower(),
                        User.significant == True,
                        User.download_enabled == True,
                    )
                    .first()
                )
                if user is not None:
                    key = page_owner.lower()
                    checkpoint = user.date_last_download_utc
                    observed_ids = [post.reddit_id for post in posts]
                    # An empty url means "unknown" (e.g. read before content-href hydrated -- see
                    # reddit_source._parse_post), not "no url" -- including it here would match
                    # every such post against every other Post row that also lacks a url.
                    observed_urls = [post.url for post in posts if post.url]
                    # A post can be fully covered without its own reddit_id ever getting a Post
                    # row: SubmittableCreator.check_duplicate_post also skips creation when the
                    # URL matches an existing post (reposts/crossposts of the same media), so a
                    # reddit_id-only check undercounts coverage on repost-heavy accounts. Match on
                    # either, same as that dedup check does.
                    #
                    # A Post row existing is not enough on its own: ambient discovery on another
                    # page (e.g. the home feed, seen right after the app starts, before this
                    # profile is ever visited) can create rows for this user's newest posts. Those
                    # are "known" in the DB but were never actually scrolled past on *this*
                    # listing, so a run of them sitting at the top of a fresh profile visit would
                    # falsely confirm coverage without scrolling at all. Only a post already
                    # covered by the *prior* confirmed checkpoint proves the boundary was reached.
                    known_rows = session.query(
                        Post.reddit_id, Post.url, Post.date_posted
                    ).filter(
                        or_(
                            Post.reddit_id.in_(observed_ids),
                            Post.url.in_(observed_urls),
                        )
                    )
                    known_reddit_ids = set()
                    known_urls = set()
                    if checkpoint is not None:
                        for reddit_id, url, date_posted in known_rows:
                            if date_posted is None or date_posted > checkpoint:
                                continue
                            known_reddit_ids.add(reddit_id)
                            if url:
                                known_urls.add(url)
                    known = {
                        post.reddit_id
                        for post in posts
                        if post.reddit_id in known_reddit_ids
                        or (post.url and post.url in known_urls)
                    }
                    streak = self._ambient_known_streaks.get(key, 0)
                    for rid in observed_ids:
                        streak = streak + 1 if rid in known else 0
                    confirmed = streak >= _AMBIENT_KNOWN_STREAK_THRESHOLD
                    self._ambient_known_streaks[key] = 0 if confirmed else streak
                    self.logger.debug(
                        "Ambient coverage check",
                        extra={
                            "page_owner": page_owner,
                            "observed_count": len(observed_ids),
                            "observed_ids": observed_ids,
                            "known_ids": sorted(known),
                            "unknown_ids": [
                                rid for rid in observed_ids if rid not in known
                            ],
                            "streak": streak,
                            "confirmed": confirmed,
                        },
                    )
                    if confirmed:
                        user.set_date_last_download_utc()
                        self.reddit_object_changed.emit()

    def handle_profile_exhausted(self, page_owner, posts):
        """Called (from a spawned thread, not the GUI thread -- see
        BrowserRedditSource._handle_profile_pagination_response and _dispatch_feed_exhausted) when
        organic browsing has reached the end of a tracked user's submitted listing, either by
        scrolling to Reddit's end-of-feed marker or by the listing rendering an end-of-listing
        marker without ever needing to scroll. The marker itself is a direct proof that nothing
        more will load, unlike the known-post-streak check above -- but it says nothing about
        whether every post it's rendering has actually been matched and downloaded yet:
        _match_and_queue_ambient_posts (which creates the Post row) is dispatched on an
        independent thread with no ordering guarantee against this one, so a post from the exact
        batch that triggered this marker can still be un-downloaded when this runs. Stamping the
        checkpoint anyway would tell every future scan of this user it can stop before reaching
        that post -- permanently. So this checks the posts itself and only stamps once every one
        of them already has a Post row; otherwise it does nothing and waits for a later visit
        (fresh navigation resets the injected script's own dedup) or an explicit scan to confirm
        coverage instead.

        The injected script's marker report has no latch of its own -- it re-reports on every
        DOM mutation while the marker is present, precisely so a deferred confirm above can
        retry once the pending download lands. That means this can get called repeatedly for a
        page that's already fully confirmed (Reddit's own hover cards, vote-state, and lazy media
        all mutate the DOM). Re-stamping in that case would push the checkpoint to a later "now"
        than any scan actually verified -- the same class of bug this whole check exists to
        remove -- so it's skipped whenever the checkpoint already covers every rendered post."""
        try:
            with self.db_handler.get_scoped_session() as session:
                user = (
                    session.query(User)
                    .filter(
                        func.lower(User.name) == page_owner.lower(),
                        User.significant == True,
                        User.download_enabled == True,
                    )
                    .first()
                )
                if user is None:
                    return
                checkpoint = user.date_last_download_utc
                if checkpoint is not None and all(
                    to_naive_utc(post.created) <= checkpoint for post in posts
                ):
                    return
                observed_ids = [post.reddit_id for post in posts]
                observed_urls = [post.url for post in posts if post.url]
                known_rows = session.query(Post.reddit_id, Post.url).filter(
                    or_(
                        Post.reddit_id.in_(observed_ids),
                        Post.url.in_(observed_urls),
                    )
                )
                known_reddit_ids = {reddit_id for reddit_id, _ in known_rows}
                known_urls = {url for _, url in known_rows if url}
                all_known = all(
                    post.reddit_id in known_reddit_ids
                    or (post.url and post.url in known_urls)
                    for post in posts
                )
                if not all_known:
                    self.logger.info(
                        "Ambient end-of-feed marker seen but not every rendered post is "
                        "downloaded yet, deferring checkpoint",
                        extra={"page_owner": page_owner, "observed_count": len(posts)},
                    )
                    return
                user.set_date_last_download_utc()
                self.reddit_object_changed.emit()
                self._ambient_known_streaks.pop(page_owner.lower(), None)
                self.logger.info(
                    "Ambient confirmed full coverage via end-of-feed",
                    extra={"page_owner": page_owner},
                )
        except Exception:
            self.logger.exception("Failed to handle profile-exhausted signal")

    def start_ambient_download(self, submissions):
        if not self.running:
            self.started_download_gui_shift()
        self.download_runner.request_download.emit({"submissions": submissions})

    def open_database_statistics_dialog(self):
        dialog = DatabaseStatisticsDialog()
        dialog.exec()

    def started_download_gui_shift(self):
        """Changes parts of the gui to display differently while there is a download session currently in progress."""
        self.running = True
        if self.settings_manager.clear_messages_on_run:
            self.output_view_model.clear()
        self.init_progress_bar()
        self.statusbar.clearMessage()
        self.progress_bar.setVisible(True)
        self.shift_download_buttons()
        self.setup_run_timer()
        self.system_tray_icon.setToolTip("Downloader For Reddit (running)")

    def finished_download_gui_shift(self):
        """Resets the GUI shift that happens when a download session is started."""
        self.running = False
        self.progress_bar.setVisible(False)
        self.shift_download_buttons()
        self.timer_widget.setVisible(False)
        self.run_time = 0
        # list models are sorted to refresh the display list and
        self.user_list_model.refresh_session()
        self.subreddit_list_model.refresh_session()
        self.check_invalid()
        self.system_tray_icon.setToolTip("Downloader For Reddit")

    def update_object_progress(self, current, total):
        self.soft_stop_download_button.setText(
            f"{self.soft_stop_button_text} ({current}/{total})"
        )

    def shift_download_buttons(self):
        self.soft_stop_download_button.setText(self.soft_stop_button_text)
        self.download_button.setVisible(not self.running)
        self.soft_stop_download_button.setVisible(self.running)
        self.terminate_download_button.setVisible(self.running)

    def check_invalid(self):
        # [mine] feat(settings): add toggle to skip invalid reddit object dialog after download
        if not self.settings_manager.show_invalid_reddit_object_dialog:
            return
        if len(self.invalid_list) > 0:
            dialog = InvalidRedditObjectDialog(self.invalid_list)
            dialog.exec()
            for ro in dialog.invalid_ros:
                if ro.remove:
                    if ro.status == "deleted":
                        rename = (
                            self.settings_manager.rename_invalidated_download_folders
                        )
                    else:
                        rename = False
                    self.remove_problem_reddit_object(ro.id, rename, ro.status)

    def setup_run_timer(self):
        """
        Starts the run timer and sets the appropriate displays visible to the user.
        """
        self.run_timer.start(1000)
        self.timer_widget.setVisible(True)

    def update_run_time(self):
        self.run_time += 1
        self.timer_label.setText(system_util.format_duration_short(self.run_time))

    def open_settings_dialog(self, **kwargs):
        """Displays the main settings dialog and calls methods that update each reddit object if needed."""
        settings = SettingsDialog(parent=self, **kwargs)
        settings.exec()

    def update_output(self):
        self.output_view_model.update_output_level()

    def display_imgur_client_information(self):
        """Opens a dialog that tells the user how many imgur credits they have remaining"""
        imgur_utils.check_credits()
        reset_date_time = datetime.fromtimestamp(imgur_utils.credit_reset_time)
        reset_time = general_utils.format_datetime(reset_date_time)
        dialog_text = (
            f"Remaining Credits: {imgur_utils.num_credits}\nReset Time: {reset_time}\n"
        )
        if injector.get_settings_manager().imgur_mashape_key:
            dialog_text += "\nFallback to the commercial API enabled!"
        QMessageBox.information(
            self, "Imgur Credits", dialog_text, QMessageBox.StandardButton.Ok
        )

    def display_about_dialog(self):
        about_dialog = AboutDialog(self)
        about_dialog.exec()

    def open_user_manual(self):
        """Opens the user manual using the default PDF viewer"""
        # manual = 'The Downloader For Reddit - User Manual.pdf'
        # if os.path.isfile(os.path.join(os.getcwd(), manual)):
        #     file = os.path.join(os.getcwd(), manual)
        # else:
        #     separator = '/' if not sys.platform == 'win32' else '\\'
        #     containing_folder, current = os.getcwd().rsplit(separator, 1)
        #     file = os.path.join(containing_folder, manual)
        # try:
        #     system_util.open_in_system(file)
        # except FileNotFoundError:
        #     self.logger.error('Unable to open user manual: Manual file not found', exc_info=True)
        #     message_dialogs.user_manual_not_found(self)
        self.logger.warning(
            "Attempt was made to open user manual.  User manual has been removed for beta version."
        )

    def closeEvent(self, event):
        """
        As absolutely ridiculous as this is, for some reason if this close event is not set, PyQt outputs a QThread
        error on application close stating that a thread has been destroyed while still running.  I'm not sure if
        having to call this event gives what ever thread it is a couple more nanoseconds to close or if the universe
        thought I had too much hair and decided I should pull it out whilst tracking this problem down.  Either way,
        this useless method stays.
        """
        self.close()

    def close(self):
        self.receiver.stop_run()
        self.download_runner.stop_pool()
        # download_runner's own QThread (dispatches start_batch calls) -- quit()/wait() are called
        # directly here, not via a queued signal, so this can't deadlock the way message_thread
        # would if its quit went through a cross-thread queued connection.
        self.download_runner.thread().quit()
        self.download_runner.thread().wait()
        self.run_timer.stop()
        self.save_main_window_settings()
        self.settings_manager.save_all()
        if injector.reddit_source is not None:
            injector.reddit_source.stop()
        super().close()

    def save_main_window_settings(self):
        self.settings_manager.main_window_geom["width"] = self.width()
        self.settings_manager.main_window_geom["height"] = self.height()
        self.settings_manager.main_window_geom["x"] = self.x()
        self.settings_manager.main_window_geom["y"] = self.y()
        self.settings_manager.horizontal_splitter_state = self.horz_splitter.sizes()
        self.settings_manager.current_user_list = self.user_lists_combo.currentText()
        self.settings_manager.current_subreddit_list = (
            self.subreddit_list_combo.currentText()
        )
        user_header = self.user_list_view.horizontalHeader()
        self.settings_manager.user_list_sort_column = user_header.sortIndicatorSection()
        self.settings_manager.user_list_sort_desc = (
            user_header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
        )
        self.settings_manager.user_list_column_order = [
            user_header.logicalIndex(i) for i in range(user_header.count())
        ]
        self.settings_manager.user_list_hidden_columns = [
            RedditObjectListModel.columns[i]
            for i in range(user_header.count())
            if user_header.isSectionHidden(i)
        ]
        subreddit_header = self.subreddit_list_view.horizontalHeader()
        self.settings_manager.subreddit_list_sort_column = (
            subreddit_header.sortIndicatorSection()
        )
        self.settings_manager.subreddit_list_sort_desc = (
            subreddit_header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
        )
        self.settings_manager.subreddit_list_column_order = [
            subreddit_header.logicalIndex(i) for i in range(subreddit_header.count())
        ]
        self.settings_manager.subreddit_list_hidden_columns = [
            RedditObjectListModel.columns[i]
            for i in range(subreddit_header.count())
            if subreddit_header.isSectionHidden(i)
        ]

        self.settings_manager.download_radio_state = (
            "SUBREDDIT"
            if self.object_tab_widget.currentIndex() == SUBREDDIT_TAB_INDEX
            else "USER"
        )

    def load_state(self):
        """
        Loads the last used user and subreddit lists from the database.  Handled here in its own method so that any
        problems with loading can be logged.
        """
        with self.db_handler.get_scoped_session() as session:
            self.load_list_combos(session)
            self.load_user_list(session)
            self.load_subreddit_list(session)

    def load_list_combos(self, session):
        user_lists = [
            x.name
            for x in session.query(RedditObjectList).filter(
                RedditObjectList.list_type == "USER"
            )
        ]
        sub_lists = [
            x.name
            for x in session.query(RedditObjectList).filter(
                RedditObjectList.list_type == "SUBREDDIT"
            )
        ]
        self.user_lists_combo.addItems(user_lists)
        self.subreddit_list_combo.addItems(sub_lists)

    def load_user_list(self, session):
        try:
            list_name = self.settings_manager.current_user_list
            if list_name == "":
                row = (
                    session.query(RedditObjectList.name)
                    .filter(RedditObjectList.list_type == "USER")
                    .first()
                )
                if row is not None:
                    list_name = row.name
            if list_name != "":
                self.user_list_model.set_list(list_name)
                self.user_lists_combo.setCurrentText(list_name)
        except:
            self.logger.exception("Failed to load user list from database")

    def load_subreddit_list(self, session):
        try:
            list_name = self.settings_manager.current_subreddit_list
            if list_name == "":
                row = (
                    session.query(RedditObjectList.name)
                    .filter(RedditObjectList.list_type == "SUBREDDIT")
                    .first()
                )
                if row is not None:
                    list_name = row.name
            if list_name != "":
                self.subreddit_list_model.set_list(list_name)
                self.subreddit_list_combo.setCurrentText(list_name)
        except:
            self.logger.exception("Failed to load subreddit list from database")

    def open_data_directory(self):
        """
        Opens the applications data directory in the default system file manager.
        """
        try:
            system_util.open_in_system(system_util.get_data_directory())
        except Exception:
            self.logger.exception("Failed to open data directory")

    def open_log_file(self):
        """
        Opens the application's log file in the default system application.
        """
        try:
            log_path = os.path.join(
                system_util.get_data_directory(), "DownloaderForReddit.log"
            )
            system_util.open_in_system(log_path)
        except Exception:
            self.logger.exception("Failed to open log file")

    def check_for_updates(self, from_menu):
        """
        Opens and runs the update checker on a separate thread. Sets self.from_menu so that other dialogs know the
        updater has been ran by the user, this will result in different dialog behaviour
        """
        self.update_check_thread = QThread()
        self.update_checker = UpdateChecker()
        self.update_checker.moveToThread(self.update_check_thread)
        self.update_check_thread.started.connect(self.update_checker.run)
        if from_menu:
            self.update_checker.update_available_signal.connect(self.update_dialog)
            self.update_checker.no_update_signal.connect(
                self.no_update_available_dialog
            )
        else:
            self.update_checker.update_available_signal.connect(self.display_update)
        self.update_checker.finished.connect(self.update_check_thread.quit)
        self.update_checker.finished.connect(self.update_checker.deleteLater)
        self.update_check_thread.finished.connect(self.update_check_thread.deleteLater)
        self.update_check_thread.start()

    def display_update(self, latest_version):
        if self.settings_manager.ignore_update != latest_version:
            self.update_dialog(latest_version)

    def update_dialog(self, update_variables):
        """Opens the update dialog"""
        update_checker = UpdateDialog(update_variables, self)
        update_checker.show()
        update_checker.exec()

    def no_update_available_dialog(self):
        message_dialogs.up_to_date_message(self)

    def display_ffmpeg_info_dialog(self):
        dialog = FfmpegInfoDialog(self)
        dialog.exec()

    def check_ffmpeg(self):
        """
        Checks that ffmpeg is installed on the host system and notifies the user if it is not installed.  Will also
        disable reddit video download depending on the user input through the dialog.
        """
        if (
            not video_merger.ffmpeg_valid
            and self.settings_manager.display_ffmpeg_warning
        ):
            disable = message_dialogs.ffmpeg_warning(self)
            self.settings_manager.download_reddit_hosted_videos = not disable
            self.settings_manager.display_ffmpeg_warning = False

    def output_command_line_options(self):
        """
        Outputs the command line options for users that run a compiled version of the application.  When compiled, the
        cli output will not be seen by the user.  This shows them what options are available.
        """
        faux_file = io.StringIO()
        cli = CLI()
        cli.parser.print_help(faux_file)
        Message.send_requested(faux_file.getvalue())

    def setup_system_tray_icon(self):
        menu = QMenu()
        menu.addAction("Download User list", self.download_user_list)
        menu.addAction("Download Subreddit List", self.download_subreddit_list)
        menu.addAction(
            "Download User List Constrained", self.download_user_list_constrained
        )
        menu.addSeparator()
        menu.addAction("Hide Window", self.hide)
        menu.addAction("Show Window", self.activate_window)
        menu.addSeparator()
        menu.addAction("Remove Icon", lambda: self.system_tray_icon.hide())
        menu.addAction("Exit", self.close)

        self.system_tray_icon.setContextMenu(menu)
        self.system_tray_icon.activated.connect(self.handle_tray_icon_click)
        self.system_tray_icon.messageClicked.connect(self.activate_window)
        self.system_tray_icon.setToolTip("Downloader For Reddit")
        if self.settings_manager.show_system_tray_icon:
            self.system_tray_icon.show()

    def handle_tray_icon_click(self, click_type):
        if click_type == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.activate_window()

    def activate_window(self):
        self.show()
        self.setWindowState(
            self.windowState() & ~Qt.WindowState.WindowMinimized
            | Qt.WindowState.WindowActive
        )
        self.activateWindow()

    def minimize_to_tray(self):
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.system_tray_icon.show()
            self.hide()
        else:
            Message.send_error("System tray icon is not available for this system.")
