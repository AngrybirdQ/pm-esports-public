#!/usr/bin/env python3
"""pm fast lane — watchlist trades at minute-level freshness.

Runs inside GitHub Actions in a job WITHOUT checkout (this file is fetched via
the API). Why a separate lane: the main collect pipeline is a 4-job serial
chain (decide -> snap -> flow -> commit) with a ~105s checkout in each job;
trades land in the repo ~8min after they were fetched and locally ~15min after
they happened (12-05/06 measurement). This lane is additive and touches
nothing in the main pipeline:

  loop (~45s):
    1. market index : state/fast_index.json @ branch fast (published locally
                      by pm_fast_index.py from the watchlist)
    2. trades        : data-api /v2/trades, batches of 20 condition ids
    3. chunk commit  : data/fast/YYYY/MM/DD/HH/<ts>-<run>.jsonl @ branch fast
                      via the contents API — no git worktree, no rebase, no
                      push race with the main pipeline (separate branch)
    4. heartbeat     : state/fast_heartbeat.json @ branch fast (liveness for
                      the local watchdog; written at the top of EVERY loop so
                      a slow poll cannot delay it; quiet periods produce no
                      chunks)
    5. hourly squash : the branch is rewritten as ONE parentless commit that
                      keeps only the last KEEP_HOURS of chunks + index +
                      heartbeat, so the branch never grows.
    3b. start guard  : a non-chain start that finds an earlier run of this
                      workflow still in progress exits at once (12-06: when
                      heartbeats could not be written, the watchdog stacked
                      one job per dispatch). Needs permissions actions:read.

Chunk rows use the exact collect.py trade schema, so PG's trade_key
(sha256 of tx|outcome|size|ts) dedupes against the slow lane. Stdlib only.
"""
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

REPO = os.environ.get("GITHUB_REPOSITORY", "")
TOKEN = os.environ.get("GH_TOKEN", "")
BRANCH = os.environ.get("PM_FAST_BRANCH", "fast")
LOOP_S = int(os.environ.get("PM_FAST_LOOP_S", "45"))
BUDGET_S = int(os.environ.get("PM_FAST_BUDGET_S", "2940"))
WINDOW_MIN = int(os.environ.get("PM_FAST_WINDOW_MIN", "15"))
KEEP_HOURS = 3
INDEX_PATH = "state/fast_index.json"
HEARTBEAT_PATH = "state/fast_heartbeat.json"
DATA_API = "https://data-api.polymarket.com/v2/trades"
BATCH = 20          # data-api /v2/trades: <=20 condition ids per request
THREADS = 8
HOT_MIN = 20        # a market traded within this window is polled every loop
# < LOOP_S: beaten at the top of every loop (~45s). 12-06: at 100 it was only
# due every 3rd loop (~136s), a hair under the watchdog's 150s stale threshold.
HEARTBEAT_S = 40
INDEX_TTL_S = 600
WORKFLOW_FILE = "fast.yml"   # in-progress runs listing for the start guard
SETTLE_S = 6                 # give the runs listing time to show this job


def now_utc():
    return datetime.now(timezone.utc)


def log(msg):
    print("%s %s" % (now_utc().strftime("%H:%M:%S"), msg), flush=True)


class ApiHttp(Exception):
    def __init__(self, code, body):
        Exception.__init__(self, "HTTP %s: %s" % (code, (body or "")[:160]))
        self.code = code
        self.body = body or ""


def api(method, path, payload=None, raw=False, attempts=4):
    """GitHub REST call. 4xx other than rate limiting are raised at once
    (caller decides); 429/403-rate/5xx/network are retried with backoff."""
    url = "https://api.github.com/repos/%s%s" % (REPO, path)
    headers = {
        "Authorization": "Bearer " + TOKEN,
        "Accept": "application/vnd.github.raw+json" if raw
                  else "application/vnd.github+json",
        "User-Agent": "pm-fast/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    data = json.dumps(payload).encode() if payload is not None else None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, method=method, headers=headers,
                                         data=data)
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read().decode("utf-8", "replace")
                return (body if raw else (json.loads(body) if body else {}))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:200]
            retryable = e.code == 429 or e.code >= 500 or (
                e.code == 403 and "rate limit" in body.lower())
            if not retryable or i == attempts - 1:
                raise ApiHttp(e.code, body)
            wait = e.headers.get("Retry-After") or str(2 * (i + 1))
            try:
                wait = int(float(wait))
            except ValueError:
                wait = 2 * (i + 1)
            log("api %s %s -> %s, retry in %ss" % (
                method, path.split("?")[0][:60], e.code, min(wait, 30)))
            time.sleep(min(wait, 30))
        except Exception as e:  # noqa: BLE001 - network hiccup, retry
            if i == attempts - 1:
                raise
            log("api %s %s -> %s: %s" % (method, path.split("?")[0][:60],
                                        type(e).__name__, e))
            time.sleep(2 * (i + 1))
    raise RuntimeError("api unreachable: %s %s" % (method, path))


# ---------------------------------------------------------------- index
def load_index(state):
    """cid -> {eid, title, q, s}; refreshed every INDEX_TTL_S, cached on
    failure so one bad read never stops the loop."""
    if state["index"] and time.time() - state["index_ts"] < INDEX_TTL_S:
        return state["index"]
    try:
        idx = json.loads(api("GET", "/contents/%s?ref=%s" % (INDEX_PATH, BRANCH), raw=True))
    except ApiHttp as e:
        if not state["index"]:
            log("index unavailable (HTTP %s); waiting" % e.code)
        return state["index"]
    markets = {}
    for m in idx.get("m") or []:
        eid = str(m.get("eid") or "")
        for mk in m.get("mk") or []:
            cid = mk.get("c")
            if cid:
                markets[cid] = {"eid": eid, "title": m.get("t"),
                                "q": mk.get("q"), "s": mk.get("s")}
    state["index"], state["index_ts"] = markets, time.time()
    log("index loaded: %d markets" % len(markets))
    return markets


# ---------------------------------------------------------------- trades
def fetch_batch(args):
    cids, meta = args
    url = DATA_API + "?condition=" + ",".join(cids) + "&limit=1000"
    err = None
    for i in range(2):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "pm-esports-fast/1.0",
                "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                d = json.loads(r.read().decode("utf-8"))
            rows = d.get("data") if isinstance(d, dict) else None
            return cids, (rows if isinstance(rows, list) else []), None
        except urllib.error.HTTPError as e:
            err = "HTTP %s" % e.code
            if e.code == 429:
                time.sleep(3 * (i + 1))
                continue
            break
        except Exception as e:  # noqa: BLE001
            err = type(e).__name__
            time.sleep(1.0)
    return cids, [], err


def poll_trades(meta, cids, cutoff_ts):
    batches = [sorted(cids)[i:i + BATCH] for i in range(0, len(cids), BATCH)]
    out, errors = [], []
    if not batches:
        return out, errors, 0
    with ThreadPoolExecutor(max_workers=THREADS) as ex:
        for got, rows, err in ex.map(fetch_batch, [(b, meta) for b in batches]):
            if err:
                errors.append(err)
                continue
            for t in rows:
                cid = t.get("condition_id") or ""
                line = meta.get(cid)
                if line is None:
                    continue
                try:
                    ts = int(t.get("timestamp") or 0)
                    if ts < cutoff_ts:
                        continue
                    size = float(t.get("size") or 0)
                    price = float(t.get("price") or 0)
                except (TypeError, ValueError):
                    continue
                tx = t.get("transaction_hash") or ""
                # same fields/format as collect.py collect_trades()
                out.append((
                    "%s|%s|%s|%s" % (tx, t.get("outcome"), size, ts),
                    ts,
                    cid,
                    {
                        "ts": datetime.fromtimestamp(ts, timezone.utc)
                              .strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "collected_ts": now_utc()
                                        .strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "condition_id": cid,
                        "event_id": line["eid"],
                        "event_title": line["title"],
                        "market_slug": line["s"],
                        "question": line["q"],
                        "outcome": t.get("outcome"),
                        "side": t.get("side"),
                        "price": price,
                        "size": size,
                        "cost_usd": round(size * price, 2),
                        "wallet": t.get("proxy_wallet") or t.get("wallet"),
                        "tx_hash": tx,
                        # provenance marker only (trade_key ignores it)
                        "lane": "fast",
                    }))
    return out, errors, len(batches)


# ---------------------------------------------------------------- branch IO
def put_file(path, content, sha=None, message="fast"):
    payload = {"message": message, "branch": BRANCH,
               "content": base64.b64encode(content.encode("utf-8")).decode()}
    if sha:
        payload["sha"] = sha
    res = api("PUT", "/contents/%s" % path, payload)
    return res.get("content", {}).get("sha")


def file_sha(path):
    """Current blob sha of a file on BRANCH (None if absent)."""
    try:
        return api("GET", "/contents/%s?ref=%s" % (path, BRANCH)).get("sha")
    except ApiHttp as e:
        if e.code == 404:
            return None
        raise


def put_heartbeat(content, sha):
    """The heartbeat is one shared file that outlives every job. A fresh job
    holds no sha for it, and a PUT without sha on an existing file is a 422
    (12-06 restart stall: every heartbeat PUT failed from the 2nd job on, the
    watchdog kept seeing a stale heartbeat and stacked one job per dispatch).
    Resolve the sha first; on 409 (another job moved it) resolve once more."""
    if not sha:
        sha = file_sha(HEARTBEAT_PATH)
    try:
        return put_file(HEARTBEAT_PATH, content, sha=sha, message="fast: heartbeat")
    except ApiHttp as e:
        if e.code != 409:
            raise
    return put_file(HEARTBEAT_PATH, content, sha=file_sha(HEARTBEAT_PATH),
                    message="fast: heartbeat")


def hour_dir(dt):
    return "data/fast/%s" % dt.strftime("%Y/%m/%d/%H")


def list_hour(dt):
    """[(name, sha)] of chunk files in one hour dir ([] if dir missing)."""
    try:
        items = api("GET", "/contents/%s?ref=%s" % (hour_dir(dt), BRANCH))
    except ApiHttp as e:
        if e.code == 404:
            return []
        raise
    return [(it.get("name"), it.get("sha")) for it in items
            if isinstance(it, dict) and it.get("type") == "file"
            and it.get("name", "").endswith(".jsonl")]


def read_heartbeat():
    try:
        return json.loads(api("GET", "/contents/%s?ref=%s" % (HEARTBEAT_PATH, BRANCH), raw=True))
    except (ApiHttp, ValueError):
        return None


def heartbeat_age():
    hb = read_heartbeat()
    if not hb or not hb.get("ts"):
        return 1e9, None
    try:
        ts = datetime.strptime(hb["ts"], "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return 1e9, hb.get("run")
    return (now_utc() - ts.replace(tzinfo=timezone.utc)).total_seconds(), hb.get("run")


def squash():
    """Rewrite the branch as ONE parentless commit keeping only the last
    KEEP_HOURS of chunks (+ index + heartbeat). Only this job writes chunks,
    so there is no chunk race; a concurrent index update from the VM is
    re-published by its own next run if it loses."""
    ref = api("GET", "/git/ref/heads/%s" % BRANCH)
    tree = api("GET", "/git/trees/%s?recursive=1" % ref["object"]["sha"])
    keep_floor = now_utc().replace(minute=0, second=0, microsecond=0)
    keep_floor -= timedelta(hours=KEEP_HOURS - 1)
    keep, drop = [], []
    for e in tree.get("tree") or []:
        if e.get("type") != "blob":
            continue
        p = e.get("path", "")
        if not p.startswith("data/fast/"):
            keep.append(e)
            continue
        try:
            hdir = datetime.strptime("/".join(p.split("/")[2:6]), "%Y/%m/%d/%H")
        except ValueError:
            keep.append(e)
            continue
        (keep if hdir >= keep_floor else drop).append(e)
    if len(drop) < 40:
        return 0
    new_tree = api("POST", "/git/trees", {"tree": [
        {"path": e["path"], "mode": e.get("mode", "100644"), "type": "blob",
         "sha": e["sha"]} for e in keep]})
    commit = api("POST", "/git/commits", {
        "message": "fast: squash (kept %d, dropped %d)" % (len(keep), len(drop)),
        "tree": new_tree["sha"], "parents": []})
    api("PATCH", "/git/refs/heads/%s" % BRANCH,
        {"sha": commit["sha"], "force": True})
    return len(drop)


def running_runs():
    """Ids of this workflow's in-progress runs, oldest first ([] if none;
    None if the listing is unavailable -> the caller relies on the heartbeat)."""
    try:
        res = api("GET", "/actions/workflows/%s/runs?status=in_progress&per_page=30"
                  % WORKFLOW_FILE)
    except ApiHttp as e:
        if e.code in (403, 404):
            return None
        raise
    ids = []
    for r in res.get("workflow_runs") or []:
        try:
            ids.append(int(r["id"]))
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(ids)


# ---------------------------------------------------------------- main loop
def main():
    started = time.time()
    run_id = os.environ.get("GITHUB_RUN_ID") or str(int(started))
    chain = False
    ev_path = os.environ.get("GITHUB_EVENT_PATH")
    if ev_path and os.environ.get("GITHUB_EVENT_NAME") == "repository_dispatch":
        try:
            with open(ev_path, encoding="utf-8") as f:
                chain = bool((json.load(f).get("client_payload") or {})
                             .get("chain"))
        except (OSError, ValueError):
            pass
    if not (REPO and TOKEN):
        log("missing GITHUB_REPOSITORY/GH_TOKEN")
        return 2
    # another lane job alive? (fresh heartbeat) A chained start overlaps on
    # purpose with the tail of the previous job so the lane never gaps.
    age, other = heartbeat_age()
    if age < 100 and not chain:
        log("lane alive (heartbeat %.0fs old, run %s) - exiting" % (age, other))
        return 0
    log("lane start run=%s chain=%s loop=%ss budget=%ss (hb age %.0fs)"
        % (run_id, chain, LOOP_S, BUDGET_S, age))
    # 12-06: heartbeat-independent single-instance guard. If heartbeats cannot
    # be written the heartbeat says "dead" while a job is still running and
    # every dispatch stacks another job (5 were running at 12-06T02:55). A
    # non-chain start yields to any earlier run still in progress; a chained
    # start is meant to overlap ONE ending job, so it yields only at >= 2.
    time.sleep(SETTLE_S)
    try:
        peers = running_runs()
    except ApiHttp as e:
        log("runs listing failed (%s) - heartbeat guard only" % e)
        peers = None
    if peers is not None:
        me = int(run_id) if run_id.isdigit() else 0
        older = [r for r in peers if r != me and (not me or r < me)]
        if len(older) >= (2 if chain else 1):
            log("another lane job in progress (runs %s) - exiting" % older[:3])
            return 0

    state = {"index": {}, "index_ts": 0.0}
    seen, hot = set(), {}
    hb_sha, last_hb = None, 0.0
    iter_no, squashed_slot, total_new, total_req, total_err = 0, None, 0, 0, 0
    empty_since = None
    stats = [0, 0, 0, 0]      # last loop's (polled, req, errs, markets) for beat()

    def beat(polled, nreq, nerr, markets):
        """Heartbeat: after a chunk, every HEARTBEAT_S when quiet, and while
        the index is empty. Resolves the shared file's sha itself, so it also
        works on a restart (12-06: PUT without sha on the existing file = 422)."""
        nonlocal hb_sha, last_hb
        if time.time() - last_hb < HEARTBEAT_S:
            return
        hb = {"ts": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
              "run": run_id, "iter": iter_no, "polled": polled,
              "req": nreq, "errs": nerr,
              "new_total": total_new, "markets": markets}
        try:
            hb_sha = put_heartbeat(json.dumps(hb, ensure_ascii=False), hb_sha)
            last_hb = time.time()
        except ApiHttp as e:
            hb_sha = None       # moved under us / listing hiccup: re-resolve
            log("heartbeat failed: %s" % e)

    while time.time() - started < BUDGET_S:
        t0 = time.time()
        try:
            beat(*stats)     # liveness first: a slow poll must not delay it
            meta = load_index(state)
            now = now_utc()
            if not meta:
                if empty_since is None:
                    empty_since = now
                elif (now - empty_since).total_seconds() > 600:
                    log("index still empty after 10min - giving up so the "
                        "watchdog can redispatch")
                    return 1
                beat(0, 0, 0, 0)     # alive even with nothing to poll
                time.sleep(LOOP_S)
                continue
            # hourly squash: first iteration of each UTC hour
            slot = now.strftime("%Y%m%d%H")
            if slot != squashed_slot:
                squashed_slot = slot
                try:
                    n = squash()
                    if n:
                        log("squash: dropped %d stale chunks" % n)
                except ApiHttp as e:
                    log("squash failed: %s" % e)
            cutoff_ts = time.time() - WINDOW_MIN * 60
            hot_cut = time.time() - HOT_MIN * 60
            hot_set = {c for c in meta if hot.get(c, 0) > hot_cut}
            if iter_no % 2 == 0:     # quiet markets every other loop (<=90s)
                cids = list(meta)
            else:
                cids = sorted(hot_set)
            rows, errors, nreq = poll_trades(meta, cids, cutoff_ts)
            total_req += nreq
            total_err += len(errors)
            fresh = []
            for key, ts, cid, rec in rows:
                if key in seen:
                    continue
                seen.add(key)
                fresh.append(rec)
                if ts > hot.get(cid, 0):
                    hot[cid] = ts
            fresh.sort(key=lambda r: (r["ts"], r["condition_id"]))
            if len(seen) > 400000:
                seen = set(k for k, *_ in rows)   # bounded memory
            if fresh:
                d = now_utc()
                path = "%s/%s-%s.jsonl" % (
                    hour_dir(d), d.strftime("%Y%m%dT%H%M%SZ"), run_id)
                body = "".join(json.dumps(r, ensure_ascii=False,
                                          separators=(",", ":")) + "\n"
                              for r in fresh)
                try:
                    put_file(path, body, message="fast: %d trades" % len(fresh))
                except ApiHttp as e:
                    if e.code not in (409, 422):
                        raise
                    log("chunk already exists (%s)" % e.code)
                total_new += len(fresh)
                log("iter %d: polled %d mk / %d req, new %d, errs %d -> %s "
                    "(%.1fs)" % (iter_no, len(cids), nreq, len(fresh),
                                 len(errors), path.rsplit("/", 1)[-1],
                                 time.time() - t0))
            elif iter_no % 4 == 0:
                log("iter %d: polled %d mk / %d req, no new trades, errs %d "
                    "(%.1fs)" % (iter_no, len(cids), nreq, len(errors),
                                 time.time() - t0))
            stats[:] = [len(cids), nreq, len(errors), len(meta)]
            beat(*stats)     # again only if this loop ran longer than HEARTBEAT_S
        except ApiHttp as e:
            log("iterate error (api): %s" % e)
            time.sleep(5)
        except Exception as e:  # noqa: BLE001 - the loop must survive
            log("iterate error: %s: %s" % (type(e).__name__, e))
            time.sleep(5)
        iter_no += 1
        time.sleep(max(1.0, LOOP_S - (time.time() - t0)))
    log("lane end run=%s iters=%d new_trades=%d req=%d errs=%d"
        % (run_id, iter_no, total_new, total_req, total_err))
    return 0


if __name__ == "__main__":
    sys.exit(main())
