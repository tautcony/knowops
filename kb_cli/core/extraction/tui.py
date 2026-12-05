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

from kb_cli.core.extraction.queue import (
    allocate_stable_group_id_from_groups,
    allocate_stable_worker_id_from_workers,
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
    _reader: threading.Thread | None = field(default=None, repr=False)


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
        self.group_id = group_id or self._allocate_initial_group_id()

    def _fetch_remote_workers_payload(self) -> dict[str, Any] | None:
        if not self.server_url:
            return None
        try:
            import httpx

            with httpx.Client(
                base_url=self.server_url,
                timeout=5.0,
                headers={"X-KB-Token": self.auth_token} if self.auth_token else None,
            ) as client:
                resp = client.get("/api/extraction/workers")
                resp.raise_for_status()
                return resp.json()
        except Exception:
            return None

    def _allocate_initial_group_id(self) -> str:
        if self.server_url:
            payload = self._fetch_remote_workers_payload()
            if payload:
                return allocate_stable_group_id_from_groups(payload.get("groups") or [], host=self.host_slug)
            return f"grp-{self.host_slug}"
        if self.root is not None:
            from kb_cli.core.extraction.queue import allocate_stable_ids_local

            gid, _ = allocate_stable_ids_local(self.root, host=self.host_slug)
            return gid
        return f"grp-{self.host_slug}"

    def _allocate_worker_id_unlocked(self) -> str:
        in_use = set(self._workers.keys())
        existing_workers: list[dict[str, Any]] = []
        if self.server_url:
            payload = self._fetch_remote_workers_payload()
            if payload:
                existing_workers = [w for g in (payload.get("groups") or []) for w in (g.get("workers") or [])]
        elif self.root is not None:
            try:
                conn = open_jobs_db(self.root)
                try:
                    from kb_cli.core.extraction.queue import _is_heartbeat_online

                    for row in conn.execute("SELECT worker_id, status, last_heartbeat FROM worker_heartbeats").fetchall():
                        existing_workers.append(
                            {
                                "worker_id": str(row["worker_id"]),
                                "online": _is_heartbeat_online(row["status"], row["last_heartbeat"]),
                            }
                        )
                finally:
                    conn.close()
            except Exception:
                pass
        return allocate_stable_worker_id_from_workers(existing_workers, host=self.host_slug, in_use=in_use)

    def _append_log(self, line: str) -> None:
        text = line.rstrip("\r\n")
        if not text:
            return
        stamp = time.strftime("%H:%M:%S")
        with self._lock:
            self._logs.append(f"{stamp} {text}")

    def _build_worker_cmd(self, worker_id: str) -> list[str]:
        cmd = [sys.executable, "-m", "kb_cli.cli"]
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
            bufsize=1,
        )
        mw = ManagedWorker(worker_id=wid, proc=proc, started_at=time.monotonic())

        def _pump() -> None:
            if proc.stdout is None:
                return
            try:
                for raw in proc.stdout:
                    self._append_log(raw)
            except Exception:
                pass

        t = threading.Thread(target=_pump, name=f"log-{wid}", daemon=True)
        mw._reader = t
        t.start()
        return mw

    def _signal_stop(self, mw: ManagedWorker) -> None:
        if mw.stopping or mw.proc.poll() is not None:
            mw.stopping = True
            return
        mw.stopping = True
        try:
            mw.proc.send_signal(signal.SIGINT)
        except Exception:
            try:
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
        with self._lock:
            active_list = [mw for mw in self._workers.values() if not mw.stopping]
            delta = clamped - len(active_list)
            if delta > 0:
                self.target_count = clamped
                for _ in range(delta):
                    mw = self._spawn_one()
                    self._workers[mw.worker_id] = mw
                    self._logs.append(f"{time.strftime('%H:%M:%S')} [tui] Spawned {mw.worker_id} (pid={mw.proc.pid})")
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
                    self._logs.append(f"{time.strftime('%H:%M:%S')} [tui] Stopping {mw.worker_id} (pid={mw.proc.pid})")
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
        if self.server_url:
            payload = self._fetch_remote_workers_payload()
            if payload:
                return {
                    str(w["worker_id"]): (
                        "active" if (w.get("status") == "active" or w.get("active_job_id")) else str(w.get("status") or "idle")
                    )
                    for g in (payload.get("groups") or [])
                    for w in (g.get("workers") or [])
                }
            return {}
        if self.root is None:
            return {}
        try:
            conn = open_jobs_db(self.root)
            try:
                rows = conn.execute("SELECT worker_id, status, active_job_id FROM worker_heartbeats").fetchall()
                return {
                    str(r["worker_id"]): ("active" if (r["status"] == "active" or r["active_job_id"]) else str(r["status"]))
                    for r in rows
                }
            finally:
                conn.close()
        except Exception:
            return {}

    def stop_all(self, timeout: float = 5.0) -> None:
        """Gracefully stop all supervised workers, terminating any stragglers after timeout."""
        with self._lock:
            self.target_count = 0
            workers = list(self._workers.values())
        for mw in workers:
            self._signal_stop(mw)

        deadline = time.monotonic() + max(0.2, timeout)
        for mw in workers:
            remaining = max(0.05, deadline - time.monotonic())
            if mw.proc.poll() is None:
                try:
                    mw.proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    try:
                        mw.proc.terminate()
                        mw.proc.wait(timeout=1.0)
                    except Exception:
                        try:
                            mw.proc.kill()
                        except Exception:
                            pass
        self.reap_exited()

    def snapshot(self) -> dict[str, Any]:
        """Collect current worker states, queue summary, active jobs, and recent logs."""
        self.reap_exited()
        now = time.monotonic()
        with self._lock:
            managed = [
                {
                    "worker_id": mw.worker_id,
                    "pid": mw.proc.pid,
                    "stopping": mw.stopping,
                    "uptime_sec": int(max(0.0, now - mw.started_at)),
                }
                for mw in sorted(self._workers.values(), key=lambda w: w.started_at)
            ]
            logs = list(self._logs)
            target = self.target_count

        queue_counts = {"queued": 0, "running": 0, "pending_merge": 0, "succeeded": 0, "failed": 0}
        hb_map: dict[str, dict[str, Any]] = {}
        running_by_worker: dict[str, dict[str, Any]] = {}
        active_jobs: list[dict[str, Any]] = []

        if self.server_url:
            payload = self._fetch_remote_workers_payload()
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
                            running_by_worker[wid] = {
                                "job_id": w.get("active_job_id"),
                                "doc_id": w.get("active_doc_id"),
                                "phase": w.get("active_phase"),
                            }
        elif self.root is not None:
            try:
                conn = open_jobs_db(self.root)
                try:
                    for row in conn.execute("SELECT status, COUNT(*) AS cnt FROM extraction_jobs GROUP BY status").fetchall():
                        st = str(row["status"])
                        if st in queue_counts:
                            queue_counts[st] = int(row["cnt"])
                    running_by_job_id: dict[str, dict[str, Any]] = {}
                    for row in conn.execute(
                        """
                        SELECT job_id, doc_id, profile_id, status, phase, lease_token, heartbeat_at
                        FROM extraction_jobs
                        WHERE status IN ('running', 'queued')
                        ORDER BY CASE status WHEN 'running' THEN 0 ELSE 1 END, submitted_at ASC
                        LIMIT 24
                        """
                    ).fetchall():
                        item = dict(row)
                        active_jobs.append(item)
                        if item.get("status") == "running":
                            running_by_job_id[str(item["job_id"])] = item
                    for row in conn.execute(
                        "SELECT worker_id, status, active_job_id, last_heartbeat FROM worker_heartbeats"
                    ).fetchall():
                        wid = str(row["worker_id"])
                        hb_map[wid] = {
                            "status": str(row["status"]),
                            "last_heartbeat": str(row["last_heartbeat"]),
                            "active_job_id": row["active_job_id"],
                        }
                        if row["active_job_id"]:
                            job_item = running_by_job_id.get(str(row["active_job_id"]))
                            running_by_worker[wid] = job_item or {"job_id": str(row["active_job_id"]), "doc_id": "-", "phase": "-"}
                finally:
                    conn.close()
            except Exception:
                pass

        workers_out: list[dict[str, Any]] = []
        active_cnt = 0
        idle_cnt = 0
        for mw in managed:
            wid = mw["worker_id"]
            hb = hb_map.get(wid, {})
            running_job = running_by_worker.get(wid)
            if mw["stopping"]:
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
            workers_out.append(
                {
                    **mw,
                    "state": state,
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
        }


def _fmt_uptime(sec: int) -> str:
    m, s = divmod(max(0, sec), 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _safe_addstr(win: Any, y: int, x: int, text: str, attr: int = 0) -> None:
    max_y, max_x = win.getmaxyx()
    if y < 0 or y >= max_y or x >= max_x:
        return
    avail = max_x - x - 1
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

        while True:
            ch = stdscr.getch()
            if ch in (ord("q"), ord("Q")):
                break
            if ch in (ord("+"), ord("=")):
                sup.scale_to(sup.target_count + 1)
            elif ch in (ord("-"), ord("_")):
                sup.scale_to(sup.target_count - 1)
            elif ord("0") <= ch <= ord("9"):
                sup.scale_to(ch - ord("0"))

            snap = sup.snapshot()
            stdscr.erase()
            max_y, max_x = stdscr.getmaxyx()

            header = (
                f" KnowOps Extraction Workers [{sup.group_id}] | Target: {snap['target']} | "
                f"Running: {snap['running']} (Active: {snap['active']}, Idle: {snap['idle']}) "
            )
            _safe_addstr(stdscr, 0, 0, header.ljust(max(1, max_x - 1)), curses.A_REVERSE | curses.A_BOLD)
            _safe_addstr(stdscr, 1, 1, f"Target: {sup.server_url or sup.root}")
            q = snap["queue"]
            q_line = (
                f"Queue: queued={q['queued']}  running={q['running']}  "
                f"pending_merge={q['pending_merge']}  succeeded={q['succeeded']}  failed={q['failed']}"
            )
            _safe_addstr(stdscr, 2, 1, q_line, c_cyan)

            row = 4
            _safe_addstr(
                stdscr,
                row,
                1,
                f"{'WORKER ID':<16} {'PID':<7} {'STATE':<9} {'JOB ID':<17} {'PHASE':<10} {'UPTIME':<8} {'DOC ID'}",
                curses.A_BOLD | curses.A_UNDERLINE,
            )
            row += 1
            worker_budget = max(2, min(len(snap["workers"]) + 1, max(3, (max_y - 10) // 2)))
            for w in snap["workers"][:worker_budget]:
                st = w["state"]
                attr = c_green if st == "active" else c_yellow if st == "stopping" else c_cyan if st == "idle" else 0
                line = (
                    f"{w['worker_id']:<16} {str(w['pid']):<7} {st:<9} "
                    f"{w['job_id'][:16]:<17} {w['phase'][:9]:<10} {_fmt_uptime(w['uptime_sec']):<8} {w['doc_id']}"
                )
                _safe_addstr(stdscr, row, 1, line, attr)
                row += 1
            if not snap["workers"]:
                _safe_addstr(stdscr, row, 1, "(no active workers — press + or 1..9 to start)", c_yellow)
                row += 1

            row += 1
            if row < max_y - 4:
                _safe_addstr(stdscr, row, 1, "Recent Worker Logs:", curses.A_BOLD)
                row += 1
                log_rows = max(0, max_y - row - 2)
                for log_line in snap["logs"][-log_rows:]:
                    attr = c_red if "failed" in log_line or "ERROR" in log_line else 0
                    _safe_addstr(stdscr, row, 1, log_line, attr)
                    row += 1

            footer = " [+/=] +1 Worker   [-/_] -1 Worker   [0-9] Set Count   [r] Refresh   [q] Stop All & Quit "
            _safe_addstr(stdscr, max_y - 1, 0, footer.ljust(max(1, max_x - 1)), curses.A_REVERSE)
            stdscr.refresh()

    try:
        curses.wrapper(_tui_main)
    except KeyboardInterrupt:
        pass
    finally:
        sup.stop_all()

    return {"workspace": str(sup.root) if sup.root else None, "server": sup.server_url, "stopped": True}
