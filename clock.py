# 时钟：睡到北京工作日 08:50，派发信号任务，然后继续睡到第二天
import json, os, sys, time, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone

BJT = timezone(timedelta(hours=8))
PAT = os.environ.get("GH_PAT", "").strip()
SIGNAL_REPO, SIGNAL_WF = "gunwheeee/ndx-signal", "daily.yml"
CLOCK_REPO, CLOCK_WF = "gunwheeee/ndx-clock", "clock.yml"
TARGET_H, TARGET_M = 8, 50
MAX_SLEEP = 5 * 3600 + 20 * 60
FIRE_WINDOW = 600
LATE_GRACE = 4 * 3600  # 迟到容忍：跑晚了也要发，交给 daily.yml 的窗口+去重兜住
CHAIN = (os.environ.get("CHAIN_INPUT") or "a").strip() or "a"


def log(m):
    print("[CLOCK] " + str(m), flush=True)


def next_target(after):
    t = after.astimezone(BJT)
    cand = t.replace(hour=TARGET_H, minute=TARGET_M, second=0, microsecond=0)
    if cand <= t:
        cand += timedelta(days=1)
    while cand.weekday() >= 5:
        cand += timedelta(days=1)
    return cand


def post(url, payload, tries=3):
    data = json.dumps(payload).encode()
    last = "unknown"
    for i in range(tries):
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Authorization": "Bearer " + PAT,
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "ndx-clock-" + CHAIN,
        })
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                if r.status == 204:
                    return True
                last = "HTTP %s" % r.status
        except urllib.error.HTTPError as e:
            last = "HTTP %s %s" % (e.code, e.read()[:150].decode("utf-8", "ignore"))
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, e)
        log("派发失败(第%d次) %s" % (i + 1, last))
        if i < tries - 1:
            time.sleep(5 * (i + 1))
    raise RuntimeError(last)


def main():
    if not PAT:
        log("缺少 GH_PAT")
        sys.exit(1)
    now = datetime.now(BJT)
    raw = (os.environ.get("TARGET_INPUT") or "").strip()
    target = next_target(now)
    if raw:
        try:
            target = datetime.fromtimestamp(int(raw), BJT)
        except Exception:
            log("target 参数无法解析，改用默认目标")
    depth = int(os.environ.get("DEPTH_INPUT") or 0)
    log("现在 %s | 目标 %s | 深度 %d | 链 %s" % (now.strftime("%F %T"), target.strftime("%F %T %a"), depth, CHAIN))
    if depth > 4000:
        log("链条深度过大，主动停止")
        return

    deadline = time.time() + MAX_SLEEP
    while True:
        left = target.timestamp() - time.time()
        if left <= 5:
            break
        if time.time() >= deadline:
            log("本轮睡满 5h20m，还剩 %.0f 分钟交给下一棒" % (left / 60))
            break
        time.sleep(min(60, max(5, left)))

    offset = time.time() - target.timestamp()
    reached = -FIRE_WINDOW <= offset <= LATE_GRACE
    log("醒来 %s | 相对目标 %+d 秒 | 可派发=%s" % (datetime.now(BJT).strftime("%F %T"), offset, reached))

    if reached:
        post("https://api.github.com/repos/%s/actions/workflows/%s/dispatches" % (SIGNAL_REPO, SIGNAL_WF), {"ref": "main"})
        log("已派发信号任务")
        nxt = next_target(datetime.now(BJT) + timedelta(minutes=FIRE_WINDOW // 60 + 5))
    elif target.timestamp() > time.time():
        nxt = target
    else:
        log("目标已过期 %.0f 分钟，超过补发容忍 %d 分钟，跳过" % (-offset / 60, LATE_GRACE // 60))
        nxt = next_target(datetime.now(BJT))

    log("下一棒目标 %s" % nxt.strftime("%F %T %a"))
    post("https://api.github.com/repos/%s/actions/workflows/%s/dispatches" % (CLOCK_REPO, CLOCK_WF),
         {"ref": "main", "inputs": {"target": str(int(nxt.timestamp())), "depth": str(depth + 1), "chain": CHAIN}})
    log("下一棒已派出")


main()
