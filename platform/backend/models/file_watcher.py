import asyncio
import os
from watchdog.events import FileSystemEventHandler
from paths import get_project_root
from models.booksim_git import (
    ensure_branch_for_edit,
    extract_booksim_source_user,
    is_watcher_suppressed,
    notify_git_status,
)

class FileChangeHandler(FileSystemEventHandler):
    def __init__(self, manager, loop):
        self.manager = manager
        self.loop = loop
        self._project_root = get_project_root()

    def _extract_username(self, filepath):
        """Extract the username from a path under logs/<username>/..."""
        try:
            rel = os.path.relpath(filepath, self._project_root)
            parts = rel.split(os.sep)
            if len(parts) >= 2 and parts[0] == "logs":
                return parts[1]
        except ValueError:
            pass
        return None

    def is_simulation_complete(self, filepath):
        # Only check the primary simulation log file (never intermediate .txt or other files)
        filename = os.path.basename(filepath)
        if not (filename.endswith('.log') and ('simulation' in filename or filename == 'simulation_output.log')):
            return False
        try:
            size = os.path.getsize(filepath)
            if size == 0:
                return False
            with open(filepath, 'rb') as f:
                if size > 16384:
                    f.seek(size - 16384)
                content = f.read().decode('utf-8', errors='ignore')
                return "Total run time" in content
        except Exception:
            return False


    def _extract_log_run_folder(self, filepath):
        """Return (username, rel_posix_path) for a direct run folder under logs/<user>/<session>/."""
        try:
            rel = os.path.relpath(filepath, self._project_root)
            parts = rel.split(os.sep)
            if len(parts) == 4 and parts[0] == "logs":
                username, session_name, entry = parts[1], parts[2], parts[3]
                if session_name in {"booksim", ".tmp", "skills", "memory"}:
                    return None, None
                if entry in {"configs", ".tmp", "booksim"} or entry.startswith("."):
                    return None, None
                return username, "/".join(parts)
        except ValueError:
            pass
        return None, None

    def _notify_logs_changed(self, *paths):
        notified: set[tuple[str, str]] = set()
        for path in paths:
            if not path:
                continue
            username, rel_path = self._extract_log_run_folder(path)
            if not username or not rel_path:
                continue
            key = (username, rel_path)
            if key in notified:
                continue
            notified.add(key)
            asyncio.run_coroutine_threadsafe(
                self.manager.send_to_user(username, {"type": "logs-changed", "path": rel_path}),
                self.loop,
            )

    def _notify(self, event):
        if not event.is_directory:
            booksim_user = extract_booksim_source_user(event.src_path)
            if booksim_user:
                if not is_watcher_suppressed(booksim_user):
                    try:
                        branch_info = ensure_branch_for_edit(booksim_user)
                        if branch_info.get("created"):
                            asyncio.run_coroutine_threadsafe(
                                notify_git_status(self.manager, booksim_user),
                                self.loop
                            )
                    except Exception:
                        pass
                rel_path = os.path.relpath(event.src_path, self._project_root)
                asyncio.run_coroutine_threadsafe(
                    self.manager.send_to_user(booksim_user, {"type": "file-changed", "path": rel_path}),
                    self.loop
                )
                return

            is_log_file = "logs" in event.src_path or event.src_path.endswith('.log')
            username = self._extract_username(event.src_path)
            
            if is_log_file:
                if self.is_simulation_complete(event.src_path):
                    msg = {"type": "simulation-completed", "path": event.src_path}
                    if username:
                        asyncio.run_coroutine_threadsafe(
                            self.manager.send_to_user(username, msg),
                            self.loop
                        )
                    else:
                        asyncio.run_coroutine_threadsafe(
                            self.manager.broadcast(msg),
                            self.loop
                        )
                    try:
                        run_dir = os.path.dirname(event.src_path)
                        for vcd_name in ("booksim.vcd.gz", "booksim.vcd"):
                            vcd_path = os.path.join(run_dir, vcd_name)
                            if os.path.isfile(vcd_path) and not os.path.isfile(f"{vcd_path}.idx"):
                                from routes.vcd_routes import ensure_vcd_index
                                asyncio.run_coroutine_threadsafe(
                                    asyncio.to_thread(ensure_vcd_index, vcd_path),
                                    self.loop
                                )
                                break
                    except Exception:
                        pass
            else:
                msg = {"type": "file-changed", "path": event.src_path}
                if username:
                    asyncio.run_coroutine_threadsafe(
                        self.manager.send_to_user(username, msg),
                        self.loop
                    )
                else:
                    asyncio.run_coroutine_threadsafe(
                        self.manager.broadcast(msg),
                        self.loop
                    )

    def on_modified(self, event):
        self._notify(event)

    def on_created(self, event):
        if event.is_directory:
            self._notify_logs_changed(event.src_path)
        else:
            self._notify(event)

    def on_deleted(self, event):
        if event.is_directory:
            self._notify_logs_changed(event.src_path)

    def on_moved(self, event):
        if event.is_directory:
            self._notify_logs_changed(event.src_path, getattr(event, "dest_path", None))


