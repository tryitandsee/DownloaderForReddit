### Startup and wiring

`main.py` takes a single-instance lock before anything else. The main window shows first; the browser starts after it, so a failed browser start does not stop the app.

Global singletons (settings, database, message queue, reddit source) come from `utils/injector.py`. `injector.peek_reddit_source()` returns the browser only if it already runs; callers that must never launch a browser use it.

### Browser

`BrowserRedditSource` (`core/reddit_source.py`) drives one persistent Chromium profile through Playwright's sync API. That API is bound to one thread, so every Python-side Playwright call goes through one single-worker executor. This also serializes all browser work.

The sync API delivers browser events (responses, bindings, context close) only while a Playwright call runs. A pump thread keeps the worker busy with short waits so events arrive promptly. When the window is closed and no page remains, the pump still makes a call, so the context's `close` event arrives and the next use relaunches the browser.

Scans and ambient browsing share one page. A second tab steals focus from the user. A scan holds the page lock for its whole run, so anything that replaces the browser (relaunch after a settings change) waits for the current scan and must run off the GUI thread.

Reddit blocks the `HeadlessChrome` user agent, so headless mode sends a normal Chrome user agent.

### Discovery

There are two ways to find posts:

1. Explicit scans. Users and subreddits share one scroll-the-listing path. A scan stops at the listing's own end marker or at the object's last-download checkpoint. The checkpoint advances only when the scan proves full coverage.
2. Ambient browsing. A script injected into every page reports new `<shreddit-post>` elements through a Playwright binding. A `fetch()` to the app does not work because Reddit's CSP blocks it. Ambient coverage signals exist only for user profile pages, so a subreddit's checkpoint advances only from explicit scans.

Both paths end at one function in `DownloadRunner` that dedupes posts and reports them to the content feed.

### Download pipeline

A download session runs `DownloadRunner` on a `QThread`. It feeds an extractor thread (submission → `Content` records) and a downloader thread (a thread pool that fetches files).

File downloads use `requests`, not the browser. They borrow the browser's user agent and cookies from a cached snapshot, and they never launch a browser to get them.

A 429 from any browser response cancels the whole session. There is no automatic resume. Stop and rate-limit checks happen at each navigation and each scroll, not only between objects.

### Messaging

Worker threads never touch the GUI. They put messages on a global queue; `MessageReceiver` drains it on its own `QThread` and emits Qt signals to the main window.

### GUI

`guiresources/*_auto.py` is generated from `.ui` files; do not edit it by hand. Add new menu items and dialogs in Python code.

Screenshot mode redacts names only at display time. Nothing redacted goes to the database or the log.

### Persistence

The database is SQLite through SQLAlchemy 1.3 with Alembic migrations. Settings live in `config.toml`; `SettingsManager` loads each setting into an attribute at startup, and `save_all()` writes all of them back.
