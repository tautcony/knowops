"""Interactive TUI supervisor for managing multiple extraction worker processes."""

from __future__ import annotations

import curses
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kb_cli.core.cli_process import cli_command
from kb_cli.core.extraction.process import terminate_process_tree
from kb_cli.core.extraction.queue import (
    allocate_stable_group_id_from_groups,
    allocate_stable_worker_id_from_workers,
    get_worker_groups_snapshot,
    local_host_slug,
    open_jobs_db,
)


@dataclass
class ManagedWorker:
    """Metadata and process handle for a supervised child worker."""

    worker_id: str
    proc: subprocess.Popen[str]
    started_at: float
    stopping: bool = False
    active_seconds: float = 0.0
    _last_state: str = "starting"
    _last_state_at: float = field(default=0.0, repr=False)
    _reader: threading.Thread | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self._last_state_at <= 0.0:
            self._last_state_at = self.started_at


class WorkerPoolSupervisor:
    """Supervises N child `kb-cli extract worker` processes with dynamic scaling."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        server_url: str | None = None,
        group_id: str | None = None,
        poll_interval: float = 1.0,
        lease_sec: int = 120,
        pi_bin: str | None = None,
        auth_token: str | None = None,
        max_workers: int = 32,
        log_maxlen: int = 200,
    ) -> None:
        self.root = Path(root).resolve() if root is not None else None
        self.server_url = server_url
        self.auth_token = (auth_token or os.environ.get("KB_CLI_WEB_TOKEN") or "").strip()
        self.host_slug = local_host_slug()
        self.poll_interval = float(poll_interval)
        self.lease_sec = int(lease_sec)
        self.pi_bin = pi_bin
        self.max_workers = max(1, int(max_workers))
        self.target_count = 0
        self._lock = threading.Lock()
        self._workers: dict[str, ManagedWorker] = {}
        self._logs: deque[str] = deque(maxlen=log_maxlen)
        self._worker_logs: dict[str, deque[str]] = {}
        self._http_client: Any = None
        self.group_id = group_id or self._allocate_initial_group_id()

    def _fetch_workers_payload(self) -> dict[str, Any] | None:
        try:
            if self.server_url:
                if self._http_client is None:
                    import httpx

                    self._http_client = httpx.Client(
                        base_url=self.server_url,
                        timeout=5.0,
                        headers={"X-KB-Token": self.auth_token} if self.auth_token else None,
                    )
                resp = self._http_client.get("/api/extraction/workers")
                resp.raise_for_status()
                return resp.json()
            if self.root is not None:
                conn = open_jobs_db(self.root)
                try:
                    return get_worker_groups_snapshot(conn)
                finally:
                    conn.close()
        except Exception:
            return None
        return None

    def _allocate_initial_group_id(self) -> str:
        payload = self._fetch_workers_payload()
        if payload:
            return allocate_stable_group_id_from_groups(payload.get("groups") or [], host=self.host_slug)
        return f"grp-{self.host_slug}"

    def _allocate_worker_id_unlocked(self) -> str:
        in_use = set(self._workers.keys())
        existing_workers: list[dict[str, Any]] = []
        payload = self._fetch_workers_payload()
        if payload:
            existing_workers = [w for g in (payload.get("groups") or []) for w in (g.get("workers") or [])]
        return allocate_stable_worker_id_from_workers(existing_workers, host=self.host_slug, in_use=in_use)

    def _append_log(self, line: str, *, worker_id: str | None = None) -> None:
        text = line.rstrip("\r\n")
        if not text:
            return
        stamp = time.strftime("%H:%M:%S")
        entry = f"{stamp} {text}"
        with self._lock:
            self._logs.append(entry)
            if worker_id:
                dq = self._worker_logs.get(worker_id)
                if dq is None:
                    dq = deque(maxlen=self._logs.maxlen or 200)
                    self._worker_logs[worker_id] = dq
                dq.append(entry)

    def _build_worker_cmd(self, worker_id: str) -> list[str]:
        cmd = cli_command()
        if not self.server_url and self.root is not None:
            cmd.extend(["--root", str(self.root)])
        cmd.extend(
            [
                "extract",
                "worker",
                "--no-tui",
                "--worker-id",
                worker_id,
                "--group-id",
                self.group_id,
                "--poll-interval",
                str(self.poll_interval),
                "--lease-sec",
                str(self.lease_sec),
            ]
        )
        if self.server_url:
            cmd.extend(["--server", self.server_url])
        if self.pi_bin:
            cmd.extend(["--pi-bin", self.pi_bin])
        if self.auth_token:
            cmd.extend(["--token", self.auth_token])
        return cmd

    def _spawn_one(self) -> ManagedWorker:
        wid = self._allocate_worker_id_unlocked()
        proc = subprocess.Popen(
            self._build_worker_cmd(wid),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
            bufsize=1,
        )
        mw = ManagedWorker(worker_id=wid, proc=proc, started_at=time.monotonic())

        def _pump() -> None:
            if proc.stdout is None:
                return
            try:
                for raw in proc.stdout:
                    self._append_log(raw, worker_id=wid)
            except Exception:
                pass

        t = threading.Thread(target=_pump, name=f"log-{wid}", daemon=True)
        mw._reader = t
        t.start()
        return mw

    def _signal_drain(self, mw: ManagedWorker) -> None:
        if mw.stopping or mw.proc.poll() is not None:
            mw.stopping = True
            return
        mw.stopping = True
        try:
            if sys.platform == "win32":
                mw.proc.send_signal(signal.CTRL_BREAK_EVENT)
            elif hasattr(signal, "SIGUSR1"):
                mw.proc.send_signal(signal.SIGUSR1)
            else:
                mw.proc.send_signal(signal.SIGINT)
        except Exception:
            pass

    def _signal_stop(self, mw: ManagedWorker, *, force: bool = False) -> None:
        if mw.proc.poll() is not None:
            mw.stopping = True
            return
        if not force and mw.stopping:
            return
        mw.stopping = True
        try:
            mw.proc.send_signal(signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGINT)
        except Exception:
            try:
                if sys.platform == "win32":
                    terminate_process_tree(mw.proc)
                else:
                    mw.proc.terminate()
            except Exception:
                pass

    def reap_exited(self) -> None:
        """Remove finished child processes from the active registry."""
        with self._lock:
            done_ids = [wid for wid, mw in self._workers.items() if mw.proc.poll() is not None]
            for wid in done_ids:
                self._workers.pop(wid, None)

    def scale_to(self, target: int) -> int:
        """Adjust running worker count to `target` (never kills active workers)."""
        clamped = max(0, min(self.max_workers, int(target)))
        self.reap_exited()
        if self._http_client is not None:
            try:
                self._http_client.close()
            except Exception:
                pass
            self._http_client = None
        with self._lock:
            active_list = [mw for mw in self._workers.values() if not mw.stopping]
            delta = clamped - len(active_list)
            if delta > 0:
                self.target_count = clamped
                for _ in range(delta):
                    mw = self._spawn_one()
                    self._workers[mw.worker_id] = mw
                    entry = f"{time.strftime('%H:%M:%S')} [tui] Spawned {mw.worker_id} (pid={mw.proc.pid})"
                    self._logs.append(entry)
                    self._worker_logs.setdefault(mw.worker_id, deque(maxlen=self._logs.maxlen or 200)).append(entry)
                return clamped
            if delta < 0:
                # Only stop idle workers (newest first); never kill active workers.
                hb_statuses = self._read_worker_statuses_unlocked()
                idle_candidates = sorted(
                    (w for w in active_list if hb_statuses.get(w.worker_id, "idle") != "active"),
                    key=lambda w: -w.started_at,
                )
                to_stop = idle_candidates[: -delta]
                for mw in to_stop:
                    self._signal_stop(mw)
                    entry = f"{time.strftime('%H:%M:%S')} [tui] Stopping {mw.worker_id} (pid={mw.proc.pid})"
                    self._logs.append(entry)
                    self._worker_logs.setdefault(mw.worker_id, deque(maxlen=self._logs.maxlen or 200)).append(entry)
                actual_target = len(active_list) - len(to_stop)
                self.target_count = actual_target
                if len(to_stop) < -delta:
                    kept_active = sum(1 for w in active_list if hb_statuses.get(w.worker_id, "idle") == "active")
                    self._logs.append(
                        f"{time.strftime('%H:%M:%S')} [tui] Scale down stopped at {actual_target} "
                        f"(kept {kept_active} active worker(s))"
                    )
                return actual_target
            self.target_count = clamped
            return clamped

    def _read_worker_statuses_unlocked(self) -> dict[str, str]:
        payload = self._fetch_workers_payload()
        if not payload:
            return {}
        return {
            str(w["worker_id"]): (
                "active" if (w.get("status") == "active" or w.get("active_job_id")) else str(w.get("status") or "idle")
            )
            for g in (payload.get("groups") or [])
            for w in (g.get("workers") or [])
        }

    def drain_all(self) -> int:
        """Ask all supervised workers to finish current jobs without claiming new ones."""
        self.reap_exited()
        if self._http_client is not None:
            try:
                self._http_client.close()
            except Exception:
                pass
            self._http_client = None
        with self._lock:
            self.target_count = 0
            workers = list(self._workers.values())
        for mw in workers:
            self._signal_drain(mw)
        alive = sum(1 for mw in workers if mw.proc.poll() is None)
        if alive > 0:
            self._append_log(
                f"[tui] Graceful quit requested: waiting for {alive} worker(s) to finish current job "
                "(press 'q' again to force quit)"
            )
        return alive

    def stop_all(self, timeout: float = 5.0) -> None:
        """Gracefully stop all supervised workers, terminating any stragglers after timeout."""
        with self._lock:
            self.target_count = 0
            workers = list(self._workers.values())
        for mw in workers:
            self._signal_stop(mw, force=True)

        deadline = time.monotonic() + max(0.2, timeout)
        for mw in workers:
            remaining = max(0.05, deadline - time.monotonic())
            if mw.proc.poll() is None:
                try:
                    mw.proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    try:
                        if sys.platform == "win32":
                            terminate_process_tree(mw.proc)
                            continue
                        mw.proc.terminate()
                        mw.proc.wait(timeout=1.0)
                    except Exception:
                        try:
                            mw.proc.kill()
                        except Exception:
                            pass
        self.reap_exited()
        if self._http_client is not None:
            try:
                self._http_client.close()
            except Exception:
                pass
            self._http_client = None

    def snapshot(self) -> dict[str, Any]:
        """Collect current worker states, queue summary, active jobs, and recent logs."""
        self.reap_exited()
        if self._http_client is not None:
            try:
                self._http_client.close()
            except Exception:
                pass
            self._http_client = None
        now = time.monotonic()
        with self._lock:
            managed_objs = sorted(self._workers.values(), key=lambda w: w.started_at)
            managed = [
                {
                    "worker_id": mw.worker_id,
                    "pid": mw.proc.pid,
                    "stopping": mw.stopping,
                    "uptime_sec": int(max(0.0, now - mw.started_at)),
                    "_mw": mw,
                }
                for mw in managed_objs
            ]
            logs = list(self._logs)
            worker_logs = {wid: list(dq) for wid, dq in self._worker_logs.items()}
            target = self.target_count

        queue_counts = {"queued": 0, "running": 0, "pending_merge": 0, "succeeded": 0, "failed": 0}
        hb_map: dict[str, dict[str, Any]] = {}
        running_by_worker: dict[str, dict[str, Any]] = {}
        active_jobs: list[dict[str, Any]] = []

        payload = self._fetch_workers_payload()
        if payload:
            summary = payload.get("summary") or {}
            queue_counts.update(summary.get("queue") or {})
            for g in payload.get("groups") or []:
                for w in g.get("workers") or []:
                    wid = str(w["worker_id"])
                    hb_map[wid] = {
                        "status": str(w.get("status") or "idle"),
                        "last_heartbeat": str(w.get("last_heartbeat_at") or ""),
                    }
                    if w.get("active_job_id"):
                        job_item = {
                            "job_id": w.get("active_job_id"),
                            "doc_id": w.get("active_doc_id"),
                            "phase": w.get("active_phase"),
                        }
                        running_by_worker[wid] = job_item
                        active_jobs.append(job_item)

        workers_out: list[dict[str, Any]] = []
        active_cnt = 0
        idle_cnt = 0
        with self._lock:
            for item in managed:
                wid = item["worker_id"]
                mw_obj: ManagedWorker = item.pop("_mw")
                hb = hb_map.get(wid, {})
                running_job = running_by_worker.get(wid)
                if item["stopping"]:
                    state = "stopping"
                elif running_job or hb.get("status") == "active":
                    state = "active"
                    active_cnt += 1
                elif hb.get("status") == "idle":
                    state = "idle"
                    idle_cnt += 1
                else:
                    state = hb.get("status") or "starting"
                    idle_cnt += 1

                if mw_obj._last_state == "active":
                    mw_obj.active_seconds += max(0.0, now - mw_obj._last_state_at)
                mw_obj._last_state = state
                mw_obj._last_state_at = now

                workers_out.append(
                    {
                        **item,
                        "state": state,
                        "busy_sec": int(mw_obj.active_seconds),
                        "job_id": (running_job or {}).get("job_id") or "-",
                        "doc_id": (running_job or {}).get("doc_id") or "-",
                        "phase": (running_job or {}).get("phase") or "-",
                        "last_heartbeat": (hb.get("last_heartbeat") or "-")[-9:].rstrip("Z") or "-",
                    }
                )

        return {
            "target": target,
            "running": len(workers_out),
            "active": active_cnt,
            "idle": idle_cnt,
            "queue": queue_counts,
            "workers": workers_out,
            "jobs": active_jobs,
            "logs": logs,
            "worker_logs": worker_logs,
        }


def _fmt_uptime(sec: int) -> str:
    m, s = divmod(max(0, sec), 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _move_worker_selection(workers: list[dict[str, Any]], selected_id: str | None, delta: int) -> str | None:
    if not workers:
        return None
    ids = [str(w["worker_id"]) for w in workers]
    if selected_id not in ids:
        return ids[0] if delta >= 0 else ids[-1]
    idx = ids.index(selected_id)
    new_idx = max(0, min(len(ids) - 1, idx + delta))
    return ids[new_idx]


def _compute_list_window(total: int, selected_idx: int | None, scroll: int, height: int) -> tuple[int, int]:
    if total <= 0 or height <= 0:
        return (0, 0)
    max_scroll = max(0, total - height)
    new_scroll = max(0, min(scroll, max_scroll))
    if selected_idx is not None:
        if selected_idx < new_scroll:
            new_scroll = selected_idx
        elif selected_idx >= new_scroll + height:
            new_scroll = selected_idx - height + 1
    end_idx = min(total, new_scroll + height)
    return (new_scroll, end_idx)


def _select_logs_for_view(snap: dict[str, Any], selected_id: str | None) -> list[str]:
    if not selected_id:
        return list(snap.get("logs") or [])
    wlogs = snap.get("worker_logs") or {}
    return list(wlogs.get(selected_id) or [])


def _safe_addstr(win: Any, y: int, x: int, text: str, attr: int = 0, *, max_width: int | None = None) -> None:
    max_y, max_x = win.getmaxyx()
    if y < 0 or y >= max_y or x < 0 or x >= max_x:
        return
    avail = max_x - x - 1
    if max_width is not None:
        avail = min(avail, max_width)
    if avail <= 0:
        return
    try:
        win.addnstr(y, x, text, avail, attr)
    except curses.error:
        pass


def run_worker_tui(
    root: Path | None = None,
    *,
    server_url: str | None = None,
    initial_workers: int = 1,
    poll_interval: float = 1.0,
    lease_sec: int = 120,
    pi_bin: str | None = None,
    auth_token: str | None = None,
) -> dict[str, Any]:
    """Launch an interactive curses TUI to dynamically scale and monitor extraction workers."""
    sup = WorkerPoolSupervisor(
        root,
        server_url=server_url,
        poll_interval=poll_interval,
        lease_sec=lease_sec,
        pi_bin=pi_bin,
        auth_token=auth_token,
    )
    sup.scale_to(max(1, int(initial_workers)))

    def _tui_main(stdscr: Any) -> None:
        curses.curs_set(0)
        stdscr.nodelay(True)
        stdscr.timeout(250)
        if curses.has_colors():
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_GREEN, -1)
            curses.init_pair(2, curses.COLOR_CYAN, -1)
            curses.init_pair(3, curses.COLOR_YELLOW, -1)
            curses.init_pair(4, curses.COLOR_RED, -1)

        c_green = curses.color_pair(1) if curses.has_colors() else 0
        c_cyan = curses.color_pair(2) if curses.has_colors() else 0
        c_yellow = curses.color_pair(3) if curses.has_colors() else 0
        c_red = curses.color_pair(4) if curses.has_colors() else 0

        draining = False
        focus_panel = "workers"  # "workers" | "logs"
        selected_worker_id: str | None = None
        worker_scroll = 0
        log_scroll = 0
        snap = sup.snapshot()

        while True:
            ch = stdscr.getch()
            max_y, max_x = stdscr.getmaxyx()
            body_top = 4
            body_bottom = max_y - 1
            list_rows = max(1, body_bottom - (body_top + 2))
            log_rows = max(1, body_bottom - (body_top + 2))

            if ch in (ord("q"), ord("Q")):
                if draining:
                    break
                if sup.drain_all() == 0:
                    break
                draining = True
            elif ch in (9, curses.KEY_BTAB):
                focus_panel = "logs" if focus_panel == "workers" else "workers"
            elif ch == 27:  # Esc -> return to viewing all logs
                selected_worker_id = None
                log_scroll = 0
            elif ch in (curses.KEY_UP, ord("k")):
                if focus_panel == "workers":
                    new_sel = _move_worker_selection(snap["workers"], selected_worker_id, -1)
                    if new_sel != selected_worker_id:
                        selected_worker_id = new_sel
                        log_scroll = 0
                else:
                    log_scroll += 1
            elif ch in (curses.KEY_DOWN, ord("j")):
                if focus_panel == "workers":
                    new_sel = _move_worker_selection(snap["workers"], selected_worker_id, 1)
                    if new_sel != selected_worker_id:
                        selected_worker_id = new_sel
                        log_scroll = 0
                else:
                    log_scroll = max(0, log_scroll - 1)
            elif ch == curses.KEY_PPAGE:
                if focus_panel == "workers":
                    new_sel = _move_worker_selection(snap["workers"], selected_worker_id, -max(1, list_rows // 2))
                    if new_sel != selected_worker_id:
                        selected_worker_id = new_sel
                        log_scroll = 0
                else:
                    log_scroll += max(1, log_rows // 2)
            elif ch == curses.KEY_NPAGE:
                if focus_panel == "workers":
                    new_sel = _move_worker_selection(snap["workers"], selected_worker_id, max(1, list_rows // 2))
                    if new_sel != selected_worker_id:
                        selected_worker_id = new_sel
                        log_scroll = 0
                else:
                    log_scroll = max(0, log_scroll - max(1, log_rows // 2))
            elif ch in (curses.KEY_END, ord("G")):
                log_scroll = 0
            elif not draining:
                if ch in (ord("+"), ord("=")):
                    sup.scale_to(sup.target_count + 1)
                elif ch in (ord("-"), ord("_")):
                    sup.scale_to(sup.target_count - 1)
                elif ord("0") <= ch <= ord("9"):
                    sup.scale_to(ch - ord("0"))

            snap = sup.snapshot()
            if draining and snap["running"] == 0:
                break
            workers = snap["workers"]
            worker_ids = [str(w["worker_id"]) for w in workers]
            if selected_worker_id and selected_worker_id not in worker_ids:
                selected_worker_id = None
                log_scroll = 0

            stdscr.erase()
            max_y, max_x = stdscr.getmaxyx()

            drain_badge = " | DRAINING (press q again to force quit)" if draining else ""
            header = (
                f" KnowOps Extraction Workers [{sup.group_id}] | Target: {snap['target']} | "
                f"Running: {snap['running']} (Active: {snap['active']}, Idle: {snap['idle']}){drain_badge} "
            )
            _safe_addstr(stdscr, 0, 0, header.ljust(max(1, max_x - 1)), curses.A_REVERSE | curses.A_BOLD)
            _safe_addstr(stdscr, 1, 1, f"Target: {sup.server_url or sup.root}")
            q = snap["queue"]
            q_line = (
                f"Queue: queued={q['queued']}  running={q['running']}  "
                f"pending_merge={q['pending_merge']}  succeeded={q['succeeded']}  failed={q['failed']}"
            )
            _safe_addstr(stdscr, 2, 1, q_line, c_cyan)

            # Left / Right split layout
            body_top = 4
            body_bottom = max_y - 1
            list_rows = max(1, body_bottom - (body_top + 2))
            log_rows = max(1, body_bottom - (body_top + 2))

            left_w = min(74, max(46, max_x * 54 // 100))
            if max_x < 92:
                left_w = max(36, max_x // 2)
            div_x = left_w
            right_x = div_x + 2
            right_w = max(10, max_x - right_x - 1)

            # Vertical divider
            for ry in range(body_top, body_bottom):
                _safe_addstr(stdscr, ry, div_x, "│", c_cyan if focus_panel == "logs" else 0, max_width=1)

            # Left panel: Workers
            sel_idx = worker_ids.index(selected_worker_id) if selected_worker_id in worker_ids else None
            worker_scroll, end_idx = _compute_list_window(len(workers), sel_idx, worker_scroll, list_rows)
            range_info = f" [{worker_scroll + 1}-{end_idx}/{len(workers)}]" if len(workers) > list_rows else ""
            w_title = f" Workers ({len(workers)}){range_info} "
            w_title_attr = (curses.A_REVERSE | curses.A_BOLD) if focus_panel == "workers" else curses.A_BOLD
            _safe_addstr(stdscr, body_top, 1, w_title.ljust(max(1, left_w - 2)), w_title_attr, max_width=left_w - 2)
            _safe_addstr(
                stdscr,
                body_top + 1,
                1,
                f" {'WORKER ID':<15} {'PID':<6} {'STATE':<8} {'JOB ID':<14} {'PHASE':<9} {'UPTIME':<6} {'BUSY':<6}",
                curses.A_BOLD | curses.A_UNDERLINE,
                max_width=left_w - 2,
            )

            row = body_top + 2
            if not workers:
                _safe_addstr(stdscr, row, 1, "(no active workers — press + or 1..9)", c_yellow, max_width=left_w - 2)
            else:
                for w in workers[worker_scroll:end_idx]:
                    wid = str(w["worker_id"])
                    st = w["state"]
                    is_sel = wid == selected_worker_id
                    prefix = ">" if is_sel else " "
                    base_attr = c_green if st == "active" else c_yellow if st == "stopping" else c_cyan if st == "idle" else 0
                    attr = (base_attr | curses.A_REVERSE) if is_sel else base_attr
                    line = (
                        f"{prefix}{wid:<15} {str(w['pid']):<6} {st:<8} "
                        f"{w['job_id'][:14]:<14} {w['phase'][:9]:<9} "
                        f"{_fmt_uptime(w['uptime_sec']):<6} {_fmt_uptime(w['busy_sec']):<6}"
                    )
                    _safe_addstr(stdscr, row, 1, line, attr, max_width=left_w - 2)
                    row += 1

            # Right panel: Logs (selected worker or all)
            logs_view = _select_logs_for_view(snap, selected_worker_id)
            max_log_scroll = max(0, len(logs_view) - log_rows)
            log_scroll = max(0, min(log_scroll, max_log_scroll))
            scroll_tag = f" [↑{log_scroll}]" if log_scroll > 0 else ""
            if selected_worker_id:
                l_title = f" Logs: {selected_worker_id} (Esc=All){scroll_tag} "
                sel_w = next((w for w in workers if w["worker_id"] == selected_worker_id), None)
                sub_info = (
                    f"job={sel_w['job_id']}  phase={sel_w['phase']}  doc={sel_w['doc_id']}"
                    if sel_w
                    else "(worker exited)"
                )
            else:
                l_title = f" Logs: All Workers{scroll_tag} "
                sub_info = "(Use ↑/↓ on Workers panel to filter by worker, Esc for all)"

            l_title_attr = (curses.A_REVERSE | curses.A_BOLD) if focus_panel == "logs" else curses.A_BOLD
            _safe_addstr(stdscr, body_top, right_x, l_title.ljust(right_w), l_title_attr, max_width=right_w)
            _safe_addstr(stdscr, body_top + 1, right_x, sub_info, c_cyan, max_width=right_w)

            end_log = len(logs_view) - log_scroll
            start_log = max(0, end_log - log_rows)
            l_row = body_top + 2
            if not logs_view:
                _safe_addstr(stdscr, l_row, right_x, "(no logs yet)", c_yellow, max_width=right_w)
            else:
                for log_line in logs_view[start_log:end_log]:
                    attr = c_red if "failed" in log_line or "ERROR" in log_line else 0
                    _safe_addstr(stdscr, l_row, right_x, log_line, attr, max_width=right_w)
                    l_row += 1

            if draining:
                footer = (
                    f" Draining {snap['running']} worker(s) — waiting for current job(s) to finish   "
                    "[q] Force Quit Now "
                )
            else:
                footer = (
                    " [Tab] Panel  [↑/↓] Select/Scroll  [Esc] All Logs  [+/-] Scale  [0-9] Count  [q] Quit (2x Force) "
                )
            _safe_addstr(stdscr, max_y - 1, 0, footer.ljust(max(1, max_x - 1)), curses.A_REVERSE)
            stdscr.refresh()

    try:
        curses.wrapper(_tui_main)
    except KeyboardInterrupt:
        pass
    finally:
        sup.stop_all()

    return {"workspace": str(sup.root) if sup.root else None, "server": sup.server_url, "stopped": True}
