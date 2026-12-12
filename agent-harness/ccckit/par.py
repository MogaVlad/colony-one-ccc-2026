"""Independent cases in parallel: a forked process pool with per-case timeouts, a memory budget and progress on stderr.

    from ccckit.par import map_cases, anytime
    outs = map_cases(solve_case, cases, timeout=20, fallback=greedy)   # list in case order; fallback(case) or a value
    best = anytime(search, cases, deadline_s=100)                      # search(case[, deadline]) yields better answers

- Workers are forked, so fn and cases need not pickle (lambdas, closures, big parsed inputs are shared copy-on-write);
  only results travel back. Worker stdout goes to stderr (the solver's stdout is the output file).
- Workers = min(cores, cases, memory budget / per-worker memory). The budget is our cgroup's memory cap (under
  ./ccc run: [limits] solver_mem for the solver and all its workers together; outside a capped cgroup: solver_mem from
  contest.toml) minus what is already in use. Per-worker memory is measured: private RSS of each worker (polled every
  0.25 s) and the peak of every finished case. The pool starts with 2 workers and doubles while that fits (with
  mem_per_worker="500M" it starts at full size). Near the cap the largest worker is killed and its case retried once
  with fewer workers (then fallback), before the kernel OOM killer acts; workers raise their oom_score_adj so a kernel
  OOM kill hits a worker, not the parent.
- A case that raises gets the fallback (first tracebacks on stderr); a worker that crashes is replaced.
- CCC_PAR_WORKERS=N forces the worker count (still memory-guarded); inside a worker, map_cases runs sequentially.
- Stats of the last call: ccckit.par.last_stats.
"""
from __future__ import annotations

import gc
import inspect
import multiprocessing as mp
import os
import re
import signal
import sys
import time
import traceback
from collections import deque
from multiprocessing.connection import wait

_CTX = mp.get_context("fork")
_IN_WORKER = False
_UNSET = object()
MB = 1 << 20
last_stats: dict = {}


# ---------------------------------------------------------------- memory

def _to_bytes(size) -> int:
    if isinstance(size, (int, float)):
        return int(size)
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGT]?)i?B?\s*", str(size), re.I)
    if not m:
        raise ValueError(f"bad size {size!r}")
    return int(float(m.group(1)) * 1024 ** "_KMGT".index(m.group(2).upper() or "_"))


def _cgroup_dirs() -> list[str]:
    try:
        rel = open("/proc/self/cgroup").read().strip().split("\n")[0].split("::", 1)[1]
    except (OSError, IndexError):
        return []
    parts = [p for p in rel.split("/") if p]
    return ["/sys/fs/cgroup/" + "/".join(parts[:i]) for i in range(len(parts), 0, -1)]


def _cg_anon(d: str) -> int:
    try:
        for ln in open(d + "/memory.stat"):
            if ln.startswith("anon "):
                return int(ln.split()[1])
    except (OSError, ValueError):
        pass
    try:
        return int(open(d + "/memory.current").read())
    except (OSError, ValueError):
        return 0


def _mem_available() -> int:
    try:
        return next(int(ln.split()[1]) * 1024 for ln in open("/proc/meminfo") if ln.startswith("MemAvailable:"))
    except (OSError, StopIteration, ValueError):
        return 8 << 30


def _solver_mem() -> int:
    """[limits] solver_mem: CCC_LIMIT_SOLVER_MEM > contest.toml > 3G."""
    env = os.environ.get("CCC_LIMIT_SOLVER_MEM")
    if env:
        return _to_bytes(env)
    try:
        import tomllib
        from .paths import repo_root
        v = (tomllib.loads((repo_root() / "contest.toml").read_text()).get("limits") or {}).get("solver_mem")
        if v:
            return _to_bytes(v)
    except Exception:  # noqa: BLE001
        pass
    return 3 << 30


def private_bytes(pid: int | None = None) -> int:
    """Memory a process owns alone (private clean + dirty + swap): for a forked worker, what it added to the cgroup."""
    tot = 0
    try:
        with open(f"/proc/{pid or 'self'}/smaps_rollup") as f:
            for ln in f:
                if ln.startswith(("Private_Clean:", "Private_Dirty:", "Swap:")):
                    tot += int(ln.split()[1])
    except (OSError, ValueError):
        return 0
    return tot * 1024


def mem_limit() -> tuple[int, str, str | None]:
    """(cap bytes, why, cgroup dir that enforces it or None). The tightest memory.max on our cgroup path; without
    one, [limits] solver_mem (so a run in a pane behaves like one under ./ccc run)."""
    best = None
    if os.environ.get("CCC_LIMIT_SOLVER_MEM"):  # explicit (tests): applies even inside a looser cgroup cap
        best = (_solver_mem(), "CCC_LIMIT_SOLVER_MEM", None)
    for d in _cgroup_dirs():
        try:
            raw = open(d + "/memory.max").read().strip()
        except OSError:
            continue
        if raw != "max":
            cap = int(raw)
            if best is None or cap - _cg_anon(d) < best[0] - (_cg_anon(best[2]) if best[2] else private_bytes()):
                best = (cap, f"cgroup {d.rsplit('/', 1)[-1]} memory.max", d)
    if best:
        return best
    return _solver_mem(), "[limits] solver_mem (no cgroup cap)", None


def mem_room() -> tuple[int, str]:
    """(bytes we may still allocate, why): cap minus what the capping cgroup (or this process) already uses,
    bounded by the machine's MemAvailable."""
    cap, why, d = mem_limit()
    used = _cg_anon(d) if d else private_bytes()
    return max(0, min(cap - used, _mem_available())), why


# ---------------------------------------------------------------- worker side

def _worker_init() -> None:
    global _IN_WORKER
    _IN_WORKER = True
    try:
        os.dup2(2, 1)  # never write into the solver's output
        sys.stdout = sys.stderr
    except OSError:
        pass
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("800")  # the kernel's OOM killer picks a worker, never the parent
    except OSError:
        pass
    try:  # die with the parent
        import ctypes
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
    except Exception:  # noqa: BLE001
        pass
    os.environ["OMP_NUM_THREADS"] = "1"
    try:  # one BLAS/torch thread per worker: the pool is the parallelism
        from threadpoolctl import threadpool_limits
        threadpool_limits(1)
    except Exception:  # noqa: BLE001
        pass
    if "torch" in sys.modules:
        try:
            sys.modules["torch"].set_num_threads(1)
        except Exception:  # noqa: BLE001
            pass


def _err(exc: BaseException) -> str:
    return "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-1500:]


def _status_kb(field: str) -> int:
    try:
        for ln in open("/proc/self/status"):
            if ln.startswith(field):
                return int(ln.split()[1])
    except (OSError, ValueError):
        pass
    return 0


def _reset_peak() -> int:
    """Reset VmHWM to the current RSS (clear_refs 5); returns the RSS in bytes, the base of the next peak."""
    try:
        with open("/proc/self/clear_refs", "w") as f:
            f.write("5")
    except OSError:
        pass
    return _status_kb("VmRSS:") * 1024


def _worker(conn, fn, cases, mode: str, takes_deadline: bool, key, maximize: bool) -> None:
    _worker_init()
    while True:
        try:
            msg = conn.recv()
        except (EOFError, OSError):
            return
        if msg is None:
            return
        i, deadline = msg
        base = _reset_peak()

        def send(kind, val):  # (kind, case, value, peak extra memory of this case in bytes)
            conn.send((kind, i, val, max(0, _status_kb("VmHWM:") * 1024 - base) if kind != "best" else 0))
        try:
            if mode == "map":
                send("done", fn(cases[i]))
                continue
            out = fn(cases[i], deadline) if takes_deadline else fn(cases[i])
            if not inspect.isgenerator(out):
                send("done", out)
                continue
            best, best_k, have, sent_at, unsent = None, None, False, 0.0, False
            for sol in out:
                k = key(sol) if key else None
                if not have or key is None or (k > best_k if maximize else k < best_k):
                    best, best_k, have, unsent = sol, k, True, True
                now = time.monotonic()
                if now >= deadline:
                    break
                if unsent and now - sent_at >= 0.2:
                    send("best", best)
                    sent_at, unsent = now, False
            out.close()
            send("done" if have else "empty", best)
        except BaseException as exc:  # noqa: BLE001 - every failure goes back to the parent
            try:
                send("err", _err(exc))
            except Exception:  # noqa: BLE001 - unpicklable result etc.
                return


class _W:
    __slots__ = ("proc", "conn", "case", "deadline", "kill_at", "best", "has_best", "priv")

    def __init__(self, proc, conn):
        self.proc, self.conn = proc, conn
        self.case = self.deadline = self.kill_at = self.best = None
        self.has_best, self.priv = False, 0


# ---------------------------------------------------------------- parent side

def _cores() -> int:
    """Cores this process may use; CCC_PAR_WORKERS caps it (the final level shares 16 threads among every agent)."""
    try:
        n = len(os.sched_getaffinity(0))
    except AttributeError:
        n = os.cpu_count() or 4
    try:
        cap = int(os.environ.get("CCC_PAR_WORKERS") or 0)
    except ValueError:
        cap = 0
    return max(1, min(n, cap)) if cap > 0 else n


def _fallback_value(fallback, case):
    if callable(fallback):
        try:
            return fallback(case)
        except Exception as exc:  # noqa: BLE001
            print(f"[par] fallback raised {type(exc).__name__}: {exc}", file=sys.stderr)
            return None
    return fallback


def _sequential(fn, cases, fallback, label: str) -> list:
    out = []
    for c in cases:
        try:
            out.append(fn(c))
        except Exception as exc:  # noqa: BLE001
            print(f"[{label}] case raised: {_err(exc)}", file=sys.stderr)
            out.append(_fallback_value(fallback, c))
    return out


def _takes_deadline(fn) -> bool:
    try:
        return len(inspect.signature(fn).parameters) >= 2
    except (TypeError, ValueError):
        return False


def _run(mode: str, fn, cases, workers, timeout, fallback, total_s, mem_per_worker, progress, label,
         key=None, maximize=False) -> list:
    global last_stats
    t0 = time.monotonic()
    cases = cases if hasattr(cases, "__getitem__") and hasattr(cases, "__len__") else list(cases)
    n = len(cases)
    if n == 0:
        return []
    takes_deadline = mode == "anytime" and _takes_deadline(fn)
    cap, cap_why, cg = mem_limit()
    room0, _ = mem_room()
    room = room0 * 0.85  # what all workers together may hold
    est = _to_bytes(mem_per_worker) if mem_per_worker else 64 * MB
    hi = max(1, min(n, workers or int(os.environ.get("CCC_PAR_WORKERS") or 0) or _cores()))
    grow = hi if mem_per_worker else min(hi, 2)  # slow start: 2 workers, doubling while measured memory fits

    def target() -> int:
        return max(1, min(grow, int(room // (est * 1.15))))

    end = t0 + total_s if total_s else None
    margin = min(0.5, 0.05 * total_s) if total_s else 0.0  # anytime: answers are in before the overall deadline
    results = [_UNSET] * n
    n_done = 0
    st = {"n": n, "ok": 0, "timeout": 0, "error": 0, "crash": 0, "fallback": 0, "retried": 0, "mem_kill": 0,
          "workers_max": 0, "cap_mb": cap // MB, "cap_why": cap_why, "room_mb": int(room0 // MB)}
    if _IN_WORKER or (target() == 1 and timeout is None and end is None and mode == "map"):
        out = _sequential(fn, cases, fallback, label)
        last_stats = {**st, "ok": n, "workers_max": 1, "secs": round(time.monotonic() - t0, 2)}
        return out

    pending = deque(range(n))
    retried: set[int] = set()
    pool: list[_W] = []
    n_err = 0

    def put(i: int, val, kind: str) -> None:
        nonlocal n_done
        if results[i] is _UNSET:
            results[i] = val
            st[kind] += 1
            n_done += 1

    def give_up(i: int, w: _W | None, kind: str) -> None:
        """Case i ends without a final answer: anytime keeps the best it reported, else the fallback."""
        if results[i] is not _UNSET:
            return
        if w is not None and w.has_best:
            put(i, w.best, "ok")
            return
        put(i, _fallback_value(fallback, cases[i]), kind)
        st["fallback"] += 1

    def retry_or_give_up(i: int, w: _W) -> None:
        if i in retried or w.has_best:
            give_up(i, w, "crash")
        else:
            retried.add(i)
            st["retried"] += 1
            pending.appendleft(i)

    def spawn() -> _W:
        a, b = _CTX.Pipe()
        p = _CTX.Process(target=_worker, args=(b, fn, cases, mode, takes_deadline, key, maximize), daemon=False)
        p.start()
        b.close()
        w = _W(p, a)
        pool.append(w)
        st["workers_max"] = max(st["workers_max"], len(pool))
        return w

    def kill(w: _W) -> None:
        try:
            w.proc.kill()
        except Exception:  # noqa: BLE001
            pass
        w.proc.join(5)
        w.conn.close()
        if w in pool:
            pool.remove(w)

    def start(w: _W, i: int) -> None:
        now = time.monotonic()
        if mode == "anytime":
            left = end - margin - now
            busy = sum(x.case is not None for x in pool) + 1
            share = left * max(busy, target()) / max(1, len(pending) + busy)
            dl = now + max(0.05, min(left, timeout or left, share))
            w.deadline, w.kill_at = dl, min(dl + max(1.0, 0.2 * (dl - now)), end)
        else:
            w.deadline = float("inf")
            w.kill_at = min(x for x in (now + timeout if timeout else None, end, float("inf")) if x is not None)
        w.case, w.best, w.has_best = i, None, False
        try:
            w.conn.send((i, w.deadline))
        except OSError:  # died while idle
            kill(w)
            pending.appendleft(i)
            w.case = None

    def handle(w: _W) -> None:
        nonlocal n_err, est, grow
        i = w.case
        try:
            kind, j, val, peak = w.conn.recv()
        except (EOFError, OSError):  # died: OOM kill, segfault, os._exit
            w.proc.join(2)
            code = w.proc.exitcode
            kill(w)
            if code in (-9, None):  # SIGKILL: memory (kernel OOM / supervise guard): retry once with fewer workers
                est = max(est, room / max(1, len(pool) + 1))
                grow = max(1, len(pool))
                retry_or_give_up(i, w)
            else:
                print(f"[{label}] case {i}: worker died (exit {code})", file=sys.stderr)
                give_up(i, w, "crash")
            return
        if kind == "best":
            w.best, w.has_best = val, True
            return
        est = max(est, peak)
        w.case = None
        if kind == "done":
            put(j, val, "ok")
        elif kind == "empty":
            give_up(j, w, "ok")
        elif kind == "err":
            if n_err < 3:
                print(f"[{label}] case {j} raised:\n{val}", file=sys.stderr)
            n_err += 1
            give_up(j, w, "error")

    def drain(until: float) -> None:
        """Last messages of busy workers (final anytime answers) before killing them."""
        while True:
            busy = [w for w in pool if w.case is not None]
            rem = until - time.monotonic()
            if not busy or rem <= 0:
                return
            for c in wait([w.conn for w in busy], timeout=rem):
                handle(next(w for w in busy if w.conn is c))

    gc.collect()
    gc.freeze()  # workers do not copy-on-write the parent's objects when their gc runs
    last_poll = last_print = t0
    try:
        while n_done < n:
            now = time.monotonic()
            if end is not None and now >= end:
                drain(now + 0.3)
                for w in [w for w in pool if w.case is not None]:
                    i = w.case
                    kill(w)
                    give_up(i, w, "timeout")
                while pending:
                    give_up(pending.popleft(), None, "timeout")
                break
            tgt = target()
            busy = [w for w in pool if w.case is not None]
            idle = [w for w in pool if w.case is None]
            if len(pool) > tgt:  # shrink: retire idle workers beyond the target
                for w in idle[max(0, tgt - len(busy)):]:
                    kill(w)
                idle = [w for w in pool if w.case is None]
            while pending and idle:
                start(idle.pop(), pending.popleft())
            while pending and len(pool) < tgt:
                start(spawn(), pending.popleft())
            busy = [w for w in pool if w.case is not None]
            if not busy:
                continue
            now = time.monotonic()
            nxt = min([w.kill_at for w in busy] + [now + 0.5])
            for c in wait([w.conn for w in busy], timeout=max(0.0, nxt - now)):
                handle(next(w for w in busy if w.conn is c))
            now = time.monotonic()
            for w in [w for w in pool if w.case is not None and now >= w.kill_at]:
                i = w.case
                kill(w)
                give_up(i, w, "timeout")
            if now - last_poll >= 0.25:  # memory: measure workers, resize the pool, kill before the cap
                last_poll = now
                for w in pool:
                    w.priv = private_bytes(w.proc.pid)
                est = max([est] + [w.priv for w in pool])
                fit = int(room // (est * 1.15))
                if pool and fit > grow:
                    grow = min(hi, 2 * grow, fit)
                used = _cg_anon(cg) if cg else private_bytes() + sum(w.priv for w in pool)
                busy = [w for w in pool if w.case is not None]
                if used > 0.92 * cap and busy:
                    w = max(busy, key=lambda x: x.priv)
                    i = w.case
                    kill(w)
                    st["mem_kill"] += 1
                    est, grow = max(est, w.priv), max(1, len(pool))
                    print(f"[{label}] memory {used // MB} MB of {cap // MB} MB ({cap_why}): killed the largest worker "
                          f"({w.priv // MB} MB, case {i}); retrying it with fewer workers", file=sys.stderr)
                    retry_or_give_up(i, w)
            if progress and now - last_print >= 5:
                last_print = now
                eta = (now - t0) / n_done * (n - n_done) if n_done else float("nan")
                print(f"[{label}] {n_done}/{n} done, {st['timeout']} timeout, {st['error']} error · {len(pool)} workers "
                      f"(~{est // MB} MB each, room {int(room0 // MB)} MB) · {now - t0:.0f}s, eta {eta:.0f}s",
                      file=sys.stderr)
    finally:
        for w in list(pool):
            kill(w)
        gc.unfreeze()
    st["secs"] = round(time.monotonic() - t0, 2)
    st["est_mb"] = int(est // MB)
    last_stats = st
    if progress:
        print(f"[{label}] {n} cases in {st['secs']:.1f}s: {st['ok']} ok, {st['timeout']} timeout, {st['error']} error, "
              f"{st['crash']} crash, {st['fallback']} fallback · up to {st['workers_max']} workers "
              f"(~{st['est_mb']} MB each; cap {cap // MB} MB: {cap_why})", file=sys.stderr)
    return results


def map_cases(fn, cases, workers: int | None = None, timeout: float | None = None, fallback=None,
              total_s: float | None = None, mem_per_worker=None, progress: bool = True, label: str = "par") -> list:
    """[fn(case) for case in cases] on a process pool, in order.

    timeout: seconds per case; a case over it (or raising, or crashing twice) gets `fallback`: a value, or a callable
    fallback(case) run in the parent (keep it cheap: a greedy answer). total_s: overall wall-clock budget; cases not
    finished by then get the fallback. mem_per_worker: expected memory per case ("500M"); measured anyway."""
    return _run("map", fn, cases, workers, timeout, fallback, total_s, mem_per_worker, progress, label)


def anytime(fn, cases, deadline_s: float, workers: int | None = None, fallback=None, key=None, maximize: bool = False,
            per_case_s: float | None = None, mem_per_worker=None, progress: bool = True, label: str = "anytime") -> list:
    """Best-so-far answer per case within deadline_s seconds overall.

    fn(case) or fn(case, deadline) is a generator that yields better and better answers (deadline: a
    time.monotonic() value; check it in long inner loops). Each case gets an equal share of the time left
    (re-split as cases finish early); at its end the case's last yield is kept (or, with key, the lowest key, the
    highest with maximize=True). A worker that overruns its share by 20% (at least 1 s) is killed and its last
    reported answer kept. A plain return value counts as one final answer. per_case_s caps each case's share."""
    return _run("anytime", fn, cases, workers, per_case_s, fallback, deadline_s, mem_per_worker, progress, label,
                key=key, maximize=maximize)
