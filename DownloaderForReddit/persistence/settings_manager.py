import logging
import os

import toml

from ..core import const
from ..database import model_enums
from ..database.model_enums import *
from ..extractors.base_extractor import BaseExtractor
from ..messaging.message import MessagePriority
from ..utils import system_util


class SettingsManager:
    def __init__(self):
        self.logger = logging.getLogger(__name__)
        self.config_file_path = os.path.join(
            system_util.get_data_directory(), "config.toml"
        )
        self.config = None
        self.load_config_file()
        self.section_dict = {}
        self.conversion_list = []
        self.supported_videos_updated = None

        # region core
        self.last_update = self.get("core", "last_update", const.FIRST_POST_EPOCH)
        self.current_user_list = self.get("core", "current_user_list", None)
        self.current_subreddit_list = self.get("core", "current_subreddit_list", None)

        base_path = os.path.expanduser("~").replace("\\", "/")
        default_save_path = system_util.join_path(
            base_path, "Downloads", "RedditDownloads"
        )
        self.user_save_directory = self.get(
            "core", "user_save_directory", default_save_path
        )
        self.subreddit_save_directory = self.get(
            "core", "subreddit_save_directory", default_save_path
        )
        self.match_file_modified_to_post_date = self.get(
            "core", "match_file_modified_to_post_date", True
        )
        # TODO: dead settings. Nothing renames download folders for invalid objects since they
        # stopped being removed (INVALID keeps the row). Remove both, the core settings widget
        # controls (core_settings_widget.py, its .ui and _auto.py), and general_utils.reformat_invalid_name.
        self.rename_invalidated_download_folders = self.get(
            "core", "rename_invalidated_download_folders", True
        )
        self.invalid_rename_format = self.get(
            "core", "invalid_rename_format", "%[dir_name](deleted)"
        )
        self.extraction_thread_count = self.get("core", "extraction_thread_count", 4)
        self.download_thread_count = self.get("core", "download_thread_count", 4)
        self.use_multi_part_downloader = self.get(
            "core", "use_multi_part_downloader", True
        )
        self.multi_part_threshold = self.get(
            "core", "multi_part_threshold", 3 * 1024 * 1024
        )
        self.multi_part_chunk_size = self.get(
            "core", "multi_part_chunk_size", 1024 * 1024
        )
        self.multi_part_thread_count = self.get("core", "multi_part_thread_count", 4)
        self.download_on_add = self.get("core", "download_on_add", False)
        self.slow_mode = self.get("core", "slow_mode", False)
        self.bulk_download_limit = self.get("core", "bulk_download_limit", 30)
        self.finish_incomplete_extractions_at_session_start = self.get(
            "core", "finish_incomplete_extractions_at_session_start", False
        )
        self.finish_incomplete_downloads_at_session_start = self.get(
            "core", "finish_incomplete_downloads_at_session_start", False
        )
        self.download_reddit_hosted_videos = self.get(
            "download_defaults", "download_reddit_hosted_videos", True
        )

        self.validate_names_before_add = self.get(
            "core", "validate_names_before_add", True
        )

        default_extractor_dict = {
            extractor.__name__: True for extractor in BaseExtractor.__subclasses__()
        }
        stored_extractor_dict = self.get(
            "core", "extractor_dict", default_extractor_dict
        )
        self.extractor_dict = {
            name: stored_extractor_dict.get(name, enabled)
            for name, enabled in default_extractor_dict.items()
        }
        # endregion

        # region Download Defaults

        default_user_download_dict = {
            "avoid_duplicates": True,  # Url duplicates
            "hash_duplicates": False,  # MD5 hashed duplicates
            "duplicate_control_method": DuplicateControlMethod.DELETE,
            "duplicate_naming_method": "%[title]",
            "duplicate_save_structure": "%[author_name]",
            "extract_self_post_links": False,
            "download_self_post_text": False,
            "self_post_file_format": "txt",
            "comment_file_format": "txt",
            "download_videos": True,
            "download_images": True,
            "download_gifs": True,
            "download_nsfw": NsfwFilter.INCLUDE,
            "extract_comments": CommentDownload.DO_NOT_DOWNLOAD,
            "download_comments": CommentDownload.DO_NOT_DOWNLOAD,
            "download_comment_content": CommentDownload.DO_NOT_DOWNLOAD,
            "comment_limit": 100,
            "comment_depth": 100,
            "comment_reply_limit": 100,
            "post_download_naming_method": "%[title]",
            "comment_naming_method": "%[author_name]-comment",
            "post_save_structure": "%[author_name]",
            "comment_save_structure": "%[post_author_name]/Comments/%[post_title]",
        }

        default_subreddit_download_dict = {
            "avoid_duplicates": True,  # Url duplicates
            "hash_duplicates": False,  # MD5 hashed duplicates
            "duplicate_control_method": DuplicateControlMethod.DELETE,
            "duplicate_naming_method": "%[title]",
            "duplicate_save_structure": "%[subreddit_name]",
            "extract_self_post_links": False,
            "download_self_post_text": False,
            "self_post_file_format": "txt",
            "comment_file_format": "txt",
            "download_videos": True,
            "download_images": True,
            "download_gifs": True,
            "download_nsfw": NsfwFilter.INCLUDE,
            "extract_comments": CommentDownload.DO_NOT_DOWNLOAD,
            "download_comments": CommentDownload.DO_NOT_DOWNLOAD,
            "download_comment_content": CommentDownload.DO_NOT_DOWNLOAD,
            "comment_limit": 100,
            "comment_depth": 100,
            "comment_reply_limit": 100,
            "post_download_naming_method": "%[title]",
            "comment_naming_method": "%[author_name]-comment",
            "post_save_structure": "%[subreddit_name]",
            "comment_save_structure": "%[post_subreddit_name]/Comments/%[post_title]",
        }

        self.user_download_defaults = self.get(
            "download_defaults",
            "user_download_defaults",
            default_user_download_dict,
            converter=self.convert_download_dict,
        )
        self.subreddit_download_defaults = self.get(
            "download_defaults",
            "subreddit_download_defaults",
            default_subreddit_download_dict,
            converter=self.convert_download_dict,
        )
        self.ensure_dict_defaults(
            self.user_download_defaults, default_user_download_dict
        )
        self.ensure_dict_defaults(
            self.subreddit_download_defaults, default_subreddit_download_dict
        )
        # endregion

        # region Output
        self.output_priority_level = self.get(
            "output",
            "output_priority_level",
            2,
            converter=self.convert_message_priority,
        )
        self.use_color_output = self.get("output", "use_color_output", True)
        self.debug_color = self.get("output", "debug_color", [0, 0, 255])
        self.info_color = self.get("output", "info_color", [0, 0, 0])
        self.warning_color = self.get("output", "warning_color", [255, 190, 0])
        self.error_color = self.get("output", "error_color", [255, 125, 0])
        self.critical_color = self.get("output", "critical_color", [255, 0, 0])
        self.requested_color = self.get("output", "requested_color", [0, 0, 0])
        self.show_priority_level = self.get("output", "show_priority_level", True)
        self.clear_messages_on_run = self.get("output", "clear_messages_on_run", True)
        self.output_saved_content_full_path = self.get(
            "output", "output_saved_content_full_path", False
        )
        # endregion

        # region Display Settings
        self.short_title_char_length = self.get(
            "display", "short_title_char_length", 15
        )
        default_tooltip_display_dict = {
            "name": True,
            "download_state": True,
            "last_download_date": False,
            "download_naming_method": False,
            "subreddit_save_method": False,
            "download_videos": False,
            "download_images": False,
            "download_comments": False,
            "download_comment_content": False,
            "download_nsfw": False,
            "date_added": False,
            "post_count": True,
            "content_count": False,
            "comment_count": False,
        }
        self.main_window_tooltip_display_dict = self.get(
            "display", "main_window_tooltip_display_dict", default_tooltip_display_dict
        )
        # Saved configs written before download_state existed hold the old key.
        if "download_enabled" in self.main_window_tooltip_display_dict:
            self.main_window_tooltip_display_dict["download_state"] = (
                self.main_window_tooltip_display_dict.pop("download_enabled")
            )
        self.scroll_to_last_added = self.get("display", "scroll_to_last_added", True)
        self.migrate_display_color_keys()
        self.colorize_manual_only_reddit_objects = self.get(
            "display", "colorize_manual_only_reddit_objects", True
        )
        self.manual_only_reddit_object_display_color = self.get(
            "display", "manual_only_reddit_object_display_color", [0, 175, 0]
        )
        self.colorize_invalid_reddit_objects = self.get(
            "display", "colorize_invalid_reddit_objects", True
        )
        self.invalid_reddit_object_display_color = self.get(
            "display", "invalid_reddit_object_display_color", [220, 0, 0]
        )
        self.colorize_disabled_reddit_objects = self.get(
            "display", "colorize_disabled_reddit_objects", True
        )
        self.disabled_reddit_object_display_color = self.get(
            "display", "disabled_reddit_object_display_color", [128, 128, 128]
        )
        self.datetime_display_format = self.get(
            "display", "datetime_display_format", "%m/%d/%Y %I:%M %p"
        )
        self.date_display_format = self.get(
            "display", "date_display_format", "%m/%d/%Y"
        )
        # endregion

        # region Database
        self.download_session_query_limit = self.get(
            "database", "download_session_query_limit", 50
        )
        self.reddit_object_query_limit = self.get(
            "database", "reddit_object_query_limit", 50
        )
        self.post_query_limit = self.get("database", "post_query_limit", 50)
        self.content_query_limit = self.get("database", "content_query_limit", 10)
        self.comment_query_limit = self.get("database", "comment_query_limit", 60)
        # endregion

        # region Notification Defaults
        self.update_notification_level = self.get(
            "notification_defaults", "update_notification_level", 0
        )
        self.ignore_update = self.get("notification_defaults", "ignore_update", None)
        self.auto_display_failed_downloads = self.get(
            "notification_defaults", "auto_display_failed_downloads", True
        )
        self.display_ffmpeg_warning = self.get(
            "notification_defaults", "display_ffmpeg_warning", True
        )
        self.large_post_update_warning = self.get(
            "notification_defaults", "large_post_update_warning", True
        )
        self.remove_reddit_object_warning = self.get(
            "notification_defaults", "remove_reddit_object_warning", True
        )
        self.remove_reddit_object_list_warning = self.get(
            "notification_defaults", "remove_reddit_object_list_warning", True
        )
        self.ask_to_sync_moved_ro_settings = self.get(
            "notification_defaults", "ask_to_sync_moved_ro_settings", True
        )
        self.check_existing_reddit_objects = self.get(
            "notification_defaults", "check_existing_reddit_objects", True
        )
        self.show_system_tray_icon = self.get(
            "notification_defaults", "show_system_tray_icon", True
        )
        self.show_system_tray_notifications = self.get(
            "notification_defaults", "show_system_tray_notifications", True
        )
        self.tray_icon_message_display_length = self.get(
            "notification_defaults", "tray_icon_message_display_length", 6
        )
        # endregion

        # region Imgur
        self.imgur_client_id = self.get("imgur", "imgur_client_id")
        self.imgur_client_secret = self.get("imgur", "imgur_client_secret")
        self.imgur_mashape_key = self.get("imgur", "imgur_mashape_key")
        # endregion

        # region Main Window GUI
        main_window_geom = {"width": 1138, "height": 570, "x": 0, "y": 0}
        self.main_window_geom = self.get(
            "main_window_gui", "main_window_geom", main_window_geom
        )
        self.horizontal_splitter_state = self.get(
            "main_window_gui", "horizontal_splitter_state", [486, 624]
        )
        self.list_order_method = self.get(
            "main_window_gui", "list_order_method", "name"
        )
        self.order_list_desc = self.get("main_window_gui", "order_list_desc", False)
        self.download_radio_state = self.get(
            "main_window_gui", "download_radio_state", "USER"
        )
        self.user_list_sort_column = self.get(
            "main_window_gui", "user_list_sort_column", 0
        )
        self.user_list_sort_desc = self.get(
            "main_window_gui", "user_list_sort_desc", False
        )
        self.subreddit_list_sort_column = self.get(
            "main_window_gui", "subreddit_list_sort_column", 0
        )
        self.subreddit_list_sort_desc = self.get(
            "main_window_gui", "subreddit_list_sort_desc", False
        )
        self.user_list_column_order = self.get(
            "main_window_gui", "user_list_column_order", []
        )
        self.subreddit_list_column_order = self.get(
            "main_window_gui", "subreddit_list_column_order", []
        )
        self.user_list_hidden_columns = self.get(
            "main_window_gui", "user_list_hidden_columns", []
        )
        self.subreddit_list_hidden_columns = self.get(
            "main_window_gui", "subreddit_list_hidden_columns", []
        )
        self.relative_time_display = self.get(
            "main_window_gui", "relative_time_display", False
        )
        # endregion

        # region Database View Dialog
        database_view_geom = {"width": 1690, "height": 920, "x": 0, "y": 0}
        self.database_view_geom = self.get(
            "database_view", "database_view_geom", database_view_geom
        )
        self.database_view_focus_model = self.get(
            "download_view", "database_view_focus_model", "REDDIT_OBJECT"
        )
        self.database_view_show_download_sessions = self.get(
            "database_view", "database_view_show_download_sessions", True
        )
        self.database_view_show_reddit_objects = self.get(
            "database_view", "database_view_show_reddit_objects", True
        )
        self.database_view_show_posts = self.get(
            "database_view", "database_view_show_posts", True
        )
        self.database_view_show_content = self.get(
            "database_view", "database_view_show_content", True
        )
        self.database_view_show_comments = self.get(
            "database_view", "database_view_show_comments", True
        )
        self.database_view_splitter_position = self.get(
            "database_view",
            "database_view_splitter_position",
            [330, 330, 330, 330, 330],
        )
        self.database_view_download_session_widget_width = self.get(
            "database_view", "database_view_download_session_widget_width", 328
        )
        self.database_view_reddit_object_widget_width = self.get(
            "database_view", "database_view_reddit_object_widget_width", 328
        )
        self.database_view_post_widget_width = self.get(
            "database_view", "database_view_post_widget_width", 328
        )
        self.database_view_content_widget_width = self.get(
            "database_view", "database_view_content_widget_width", 328
        )
        self.database_view_comment_widget_width = self.get(
            "database_view", "database_view_comment_widget_width", 328
        )
        self.database_view_post_text_font = self.get(
            "database_view", "database_view_post_text_font", "Times"
        )
        self.database_view_post_text_font_size = self.get(
            "database_view", "database_view_post_text_font_size", 10
        )
        self.database_view_icon_size = self.get(
            "database_view", "database_view_icon_size", 250
        )

        self.database_view_download_session_order = self.get(
            "database_view", "database_view_download_session_order", "id"
        )
        self.database_view_download_session_desc_order = self.get(
            "database_view", "database_view_download_session_desc_order", False
        )
        self.database_view_reddit_object_order = self.get(
            "database_view", "database_view_reddit_object_order", "name"
        )
        self.database_view_reddit_object_desc_order = self.get(
            "databae_view", "database_view_reddit_object_desc_order", False
        )
        self.database_view_post_order = self.get(
            "database_view", "database_view_post_order", "title"
        )
        self.database_view_post_desc_order = self.get(
            "database_view", "database_view_post_desc_order", False
        )
        self.database_view_content_order = self.get(
            "database_view", "database_view_content_order", "title"
        )
        self.database_view_content_desc_order = self.get(
            "database_view", "database_view_content_desc_order", False
        )
        self.database_view_comment_order = self.get(
            "database_view", "database_view_comment_order", "id"
        )
        self.database_view_comment_desc_order = self.get(
            "database_view", "database_view_comment_desc_order", False
        )

        self.database_view_download_session_infinite_scroll = self.get(
            "database_view", "database_view_download_session_infinite_scroll", False
        )
        self.database_view_reddit_object_infinite_scroll = self.get(
            "database_view", "database_view_reddit_object_infinite_scroll", False
        )
        self.database_view_post_infinite_scroll = self.get(
            "database_view", "database_view_post_infinite_scroll", False
        )
        self.database_view_content_infinite_scroll = self.get(
            "database_view", "database_view_content_infinite_scroll", False
        )
        self.database_view_comment_infinite_scroll = self.get(
            "database_view", "database_view_comment_infinite_scroll", False
        )

        self.default_database_view_post_headers = {
            "title": True,
            "date_posted": True,
            "self_post": True,
            "text": True,
            "url": True,
            "domain": True,
            "author": True,
            "subreddit": True,
            "nsfw": True,
            "extracted": False,
            "extraction_date": True,
            "extraction_error": False,
            "error_message": False,
        }
        self.database_view_post_table_headers = self.get(
            "database_view",
            "database_view_post_table_headers",
            self.default_database_view_post_headers,
        )
        self.default_database_view_comment_headers = {
            "author": True,
            "id": False,
            "body": True,
            "body_html": False,
            "subreddit": False,
            "reddit_id": False,
            "date_posted": True,
        }
        self.database_view_comment_tree_headers = self.get(
            "database_view",
            "database_view_comment_tree_headers",
            self.default_database_view_comment_headers,
        )
        default_quick_filters = {
            "Download Sessions With Activity": [
                {
                    "model": "DOWNLOAD_SESSION",
                    "field": "total_activity_count",
                    "operator": "gt",
                    "value": 0,
                }
            ],
            "Download Sessions With Posts": [
                {
                    "model": "DOWNLOAD_SESSION",
                    "field": "content_count",
                    "operator": "gt",
                    "value": 0,
                }
            ],
            "Download Sessions With Content": [
                {
                    "model": "DOWNLOAD_SESSION",
                    "field": "content_count",
                    "operator": "gt",
                    "value": 0,
                }
            ],
            "Download Sessions With Comments": [
                {
                    "model": "DOWNLOAD_SESSION",
                    "field": "comment_count",
                    "operator": "gt",
                    "value": 0,
                }
            ],
            "Significant Reddit Objects Only": [
                {
                    "model": "REDDIT_OBJECT",
                    "field": "significant",
                    "operator": "eq",
                    "value": True,
                }
            ],
            "Non Significant Reddit Objects Only": [
                {
                    "model": "REDDIT_OBJECT",
                    "field": "significant",
                    "operator": "eq",
                    "value": False,
                }
            ],
            "Currently Used Reddit Objects Only": [
                {
                    "model": "REDDIT_OBJECT",
                    "field": "list_count",
                    "operator": "gt",
                    "value": 0,
                }
            ],
            "Currently Non-Used Reddit Objects Only": [
                {
                    "model": "REDDIT_OBJECT",
                    "field": "list_count",
                    "operator": "lte",
                    "value": 0,
                }
            ],
            "Self Posts Only": [
                {"model": "POST", "field": "is_self", "operator": "eq", "value": True}
            ],
            "No Self Posts": [
                {"model": "POST", "field": "is_self", "operator": "eq", "value": False}
            ],
            "Content From Posts Only": [
                {
                    "model": "CONTENT",
                    "field": "comment_id",
                    "operator": "eq",
                    "value": None,
                }
            ],
            "Content From Comments Only": [
                {
                    "model": "CONTENT",
                    "field": "comment_id",
                    "operator": "not",
                    "value": None,
                }
            ],
            "Comments With Content": [
                {
                    "model": "COMMENT",
                    "field": "content_count",
                    "operator": "gt",
                    "value": 0,
                }
            ],
            "Comments Without Content": [
                {
                    "model": "COMMENT",
                    "field": "content_count",
                    "operator": "lte",
                    "value": 0,
                }
            ],
        }
        self.database_view_quick_filters = self.get(
            "database_view",
            "database_view_quick_filters",
            default_quick_filters,
            self.convert_quick_filters,
        )

        default_database_view_default_filters = {
            "Database View": [
                {
                    "model": "REDDIT_OBJECT",
                    "field": "significant",
                    "operator": "eq",
                    "value": True,
                }
            ],
            "Download Session View": [
                {
                    "model": "DOWNLOAD_SESSION",
                    "field": "total_activity_count",
                    "operator": "gt",
                    "value": 0,
                }
            ],
            "Reddit Object View": [
                {
                    "model": "REDDIT_OBJECT",
                    "field": "significant",
                    "operator": "eq",
                    "value": True,
                }
            ],
            "Post View": [],
            "Content View": [],
            "Comment View": [],
            "Failed Extract View": [],
            "Failed Downloads View": [],
        }
        self.database_view_default_filters = self.get(
            "database_view",
            "database_view_default_filters",
            default_database_view_default_filters,
        )
        # endregion

        # region Export
        self.export_file_path = self.get(
            "export", "export_file_path", self.user_save_directory
        )
        self.export_file_type = self.get("export", "export_file_type", "JSON")
        self.export_nested_objects = self.get("export", "export_nested_objects", False)
        # endregion

        # region Misc Dialogs
        self.settings_dialog_geom = self.get(
            "misc_dialogs",
            "settings_dialog_geom",
            {"width": 1169, "height": 820, "x": 0, "y": 0},
        )
        self.database_statistics_geom = self.get(
            "misc_dialogs", "database_statistics_geom", None
        )
        # endregion

        # region Browser
        self.browser_headless = self.get("browser", "browser_headless", False)
        # endregion

    def migrate_display_color_keys(self):
        """
        Carries saved color slots over to the download_state names. Saved "disabled" (red) becomes
        "invalid" and saved "new" (green) becomes "manual_only". Saved "inactive" (blue) is dropped so
        "disabled" falls back to its gray default. A saved "disabled" key is only an old one while no
        "invalid" key exists, since later saves write the new "disabled" slot.
        """
        display = self.config.get("display")
        if display is None:
            return
        for prefix in ("colorize_{}_reddit_objects", "{}_reddit_object_display_color"):
            old_new, old_disabled, old_inactive = (
                prefix.format(name) for name in ("new", "disabled", "inactive")
            )
            invalid = prefix.format("invalid")
            manual_only = prefix.format("manual_only")
            if invalid not in display and old_disabled in display:
                display[invalid] = display.pop(old_disabled)
            if old_new in display:
                saved = display.pop(old_new)
                display.setdefault(manual_only, saved)
            display.pop(old_inactive, None)

    def load_config_file(self):
        try:
            with open(self.config_file_path, encoding="utf-8") as file:
                self.config = toml.load(file)
        except FileNotFoundError:
            self.logger.info("No config file found.  Generating new file")
            self.generate_default_config()
        except:
            self.logger.warning("Failed to load config file", exc_info=True)
            self.generate_default_config()

    def generate_default_config(self):
        self.config = {
            "title": "Downloader For Reddit configuration file",
            "warning": "Users are free to change these values directly, but do so carefully.  Values that are "
            "directly modified in this file and not through an application window may cause "
            "unpredictable behavior (but most likely crashing) if the values entered are not accounted "
            "for by the application.",
        }
        with open(self.config_file_path, "w", encoding="utf-8") as file:
            toml.dump(self.config, file)

    def save_all(self):
        for section, key_list in self.section_dict.items():
            for key in key_list:
                value = self.get_save_value(key)
                try:
                    self.config[section][key] = value
                except KeyError:
                    self.config[section] = {key: value}
        with open(self.config_file_path, "w") as file:
            toml.dump(self.config, file)

    def get_save_value(self, key):
        value = getattr(self, key)
        if key in self.conversion_list:
            return value.value
        return value

    def get(self, section, key, default_value=None, converter=None):
        """
        Attempts to extract the value from the config object that is loaded from a config file.  The default value is
        returned if the key is not found in the config.
        :param section: The section that the key is located in.
        :param key: The key to the value that is needed.
        :param default_value: The value that will be returned if the key is not found in the config object.
        :param converter: Optional.  Object that should wrap the value loaded from the config file.  Since objects such
                          as ModelEnums are not able to be stored in the config file, a storable value is used instead.
                          When a container is supplied the supplied container object will be initialized with the value
                          loaded from the config file.
        :return: The value as stored in the configuration.
        """
        self.map_section(section, key)
        try:
            value = self.config[section][key]
        except KeyError:
            value = default_value
        if converter is None:
            return value
        return converter(value)

    def map_section(self, section, key):
        try:
            key_list = self.section_dict[section]
            key_list.append(key)
        except KeyError:
            self.section_dict[section] = [key]

    def convert_download_dict(self, download_dict):
        converts = {}
        for key, value in download_dict.items():
            if type(value) == str and value.startswith("<") and value.endswith(">"):
                class_name = value.split(".")[0][1:]
                n = int(value.split(":")[1].strip(">"))
                e = getattr(model_enums, class_name)(n)
                converts[key] = e
        download_dict.update(converts)
        return download_dict

    def convert_message_priority(self, priority):
        self.conversion_list.append("output_priority_level")
        return MessagePriority(priority)

    def convert_quick_filters(self, quick_filters):
        for filter_list in quick_filters.values():
            for filter_dict in filter_list:
                if "value" not in filter_dict:
                    filter_dict["value"] = None
        return quick_filters

    def ensure_dict_defaults(self, loaded_dict: dict, default_dict: dict) -> None:
        """
        Ensures that a dictionary has all keys and values from a default dictionary.
        For keys present in the default dictionary but missing in the first dictionary,
        adds the corresponding key-value pair from the default dictionary to the first.
        If the value associated with a key is also a dictionary, recursively applies the
        same process to nested dictionaries.

        :param loaded_dict: The dictionary to update. Missing keys will be filled in from
            the default_dict.
        :param default_dict: The dictionary containing default key-value pairs to use
            when they are absent in the loaded_dict.
        :return: None; operation occurs in-place modifying loaded_dict.
        """
        for key, value in default_dict.items():
            if key not in loaded_dict:
                loaded_dict[key] = value
            elif type(value) == dict:
                self.ensure_dict_defaults(loaded_dict[key], value)
