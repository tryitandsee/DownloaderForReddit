import threading

from PyQt6.QtWidgets import QCheckBox, QVBoxLayout

from DownloaderForReddit.utils import injector

from .abstract_settings_widget import AbstractSettingsWidget


class BrowserSettingsWidget(AbstractSettingsWidget):
    def __init__(self):
        super().__init__(init_ui=False)
        self.setWindowTitle("Browser")

        self.headless_checkbox = QCheckBox(
            "Run browser in headless mode (no visible window)"
        )

        layout = QVBoxLayout()
        layout.addWidget(self.headless_checkbox)
        layout.addStretch()
        self.setLayout(layout)

    @property
    def description(self):
        return (
            "Configure the browser used for Reddit discovery. Changes apply without a "
            "restart: the browser closes and opens again with the new settings.<br><br>"
            "During a download, the browser waits for the current user or subreddit scan "
            "to finish, then restarts. The download then continues."
        )

    def load_settings(self):
        self.headless_checkbox.setChecked(self.settings.browser_headless)

    def apply_settings(self):
        new_headless = self.headless_checkbox.isChecked()
        if self.settings.browser_headless == new_headless:
            return
        self.settings.browser_headless = new_headless
        source = injector.peek_reddit_source()
        if source is not None:
            # relaunch_context waits for any running scan; keep that off the GUI thread.
            threading.Thread(target=source.relaunch_context, daemon=True).start()
