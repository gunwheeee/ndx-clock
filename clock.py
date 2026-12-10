# 时钟：睡到北京工作日 08:50，派发信号任务，然后继续睡到第二天
import json, os, sys, time, urllib.error, urllib.request
from urllib.parse import quote
from datetime import datetime, timedelta, timezone

BJT = timezone(timedelta(hours=8))
PAT = os.environ.get("GH_PAT", "").strip()
SIGNAL_REPO, SIGNAL_WF = "gunwheeee/ndx-signal", "daily.yml"
CLOCK_REPO, CLOCK_WF = "gunwheeee/ndx-clock", "clock.yml"
TARGET_H, TARGET_M = 8, 50
# 300 分钟（原来 320）：与 job timeout 350 分之间留 50 分钟换班余量。
# 2026-12-09 的 #138 就是睡到换班点没成功派出下一棒、直接撞上 350 分 timeout 被杀，
# 结果 a 链（08:50 槽位）永久消失，12-10 早上没人派发。余量必须够宽。
MAX_SLEEP = 5 * 3600
FIRE_WINDOW = 600
LATE_GRACE = 4 * 3600
GUARD = (os.environ.get("GUARD_INPUT") or "").strip() == "1"
GUARD_H, GUARD_M = 9, 15  # 哨兵复查时间（北京时间）
EARLY_GRACE = 60  # 最多容忍提前 60 秒；再早就算「还没到」，交给下一棒继续睡
BEAT_SEC = 30 * 60  # 心跳间隔：每 30 分钟留一行日志，用于判断长睡是否被掐断
SLOT = int((os.environ.get("SLOT_INPUT") or "0").strip() or 0)  # 本链的槽位序号
# 槽位偏移（分钟）：0 = 主链 08:50；1 = 快兜底 08:52（主链一旦断，两分钟内就补上；
# 主链正常时信号任务已经在跑，会被 busy 检查挡住，不会重复推送）；
# 2 = 慢兜底 09:20（信号任务实测要跑 7~9 分钟，必须错开够久才看得到存档）。
SLOT_OFFSET = {0: 0, 1: 2, 2: 30}
CHAIN = (os.environ.get("CHAIN_INPUT") or "a").strip() or "a"


def log(m):
    print("[CLOCK] " + str(m), flush=True)


def diag(m):
    """诊断埋点：只写日志，任何情况下都不抛异常，绝不影响主流程。"""
    try:
        print("[DIAG] " + str(m), flush=True)
    except Exception:
        pass


def next_target(after):
    t = after.astimezone(BJT)
    cand = t.replace(hour=TARGET_H, minute=TARGET_M, second=0, microsecond=0)
    if cand <= t:
        cand += timedelta(days=1)
    while cand.weekday() >= 5:
        cand += timedelta(days=1)
    return cand


def slot_shift(t):
    """按槽位把目标时间错开：主链 08:50、快兜底 08:52、慢兜底 09:20。"""
    return t + timedelta(minutes=SLOT_OFFSET.get(SLOT, SLOT * 15))


def post(url, payload, tries=3):
    data = json.dumps(payload).encode()
    last = "unknown"
    t_post = time.time()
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
                    diag("POST 成功 第%d次 耗时%.2fs" % (i + 1, time.time() - t_post))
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


def post_soft(url, payload, rounds=10, gap=30):
    """派棒专用：失败绝不抛异常，多轮重试后再放弃。
    一次网络抖动就把整条链弄断，代价太大（12-09 就是这么断的）。"""
    for k in range(rounds):
        try:
            post(url, payload, tries=2)
            return True
        except Exception as e:
            diag("派棒失败 第%d/%d轮 %s" % (k + 1, rounds, e))
            if k < rounds - 1:
                time.sleep(gap)
    log("派棒连续 %d 轮失败，放弃本棒" % rounds)
    return False


def archive_exists(day):
    """True=有存档 / False=确认没有 / None=查不清"""
    url = "https://api.github.com/repos/%s/contents/%s?ref=main" % (
        SIGNAL_REPO, quote("结果/%s.txt" % day))
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + PAT,
        "Accept": "application/vnd.github+json",
        "User-Agent": "ndx-clock-guard",
    })
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return r.status == 200
    except urllib.error.HTTPError as e:
        return False if e.code == 404 else None
    except Exception:
        return None


def signal_busy():
    """信号仓有没有 daily.yml 正在跑。True=在跑 / False=没在跑 / None=查不清"""
    url = "https://api.github.com/repos/%s/actions/runs?status=in_progress&per_page=5" % SIGNAL_REPO
    reqq = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + PAT,
        "Accept": "application/vnd.github+json",
        "User-Agent": "ndx-clock-busy",
    })
    try:
        with urllib.request.urlopen(reqq, timeout=25) as r:
            d = json.loads(r.read())
            return len(d.get("workflow_runs", [])) > 0
    except Exception:
        return None


def catchup(now):
    """启动即补漏：已经过了 08:50、还在推送窗口内、当天又没存档、信号也没在跑，
    就立刻补发一次。这样只要还有任何一棒活着，那一天就不会真的漏掉。"""
    if now.weekday() >= 5:
        return
    mins = now.hour * 60 + now.minute
    if mins < TARGET_H * 60 + TARGET_M or mins > 15 * 60:
        return
    day = now.strftime("%Y-%m-%d")
    already = archive_exists(day)
    diag("补漏检查 date=%s 存档=%s" % (day, {True: "有", False: "无", None: "查不清"}[already]))
    if already is not False:
        return
    busy = signal_busy()
    diag("补漏检查 信号任务在跑=%s" % {True: "是", False: "否", None: "查不清"}[busy])
    if busy is not False:
        return
    post("https://api.github.com/repos/%s/actions/workflows/%s/dispatches" % (SIGNAL_REPO, SIGNAL_WF), {"ref": "main"})
    log("补漏：%s 当天无存档且无任务在跑，已补发一次" % day)


def main():
    if not PAT:
        log("缺少 GH_PAT")
        sys.exit(1)
    now = datetime.now(BJT)
    raw = (os.environ.get("TARGET_INPUT") or "").strip()
    target = slot_shift(next_target(now))
    if raw:
        try:
            target = datetime.fromtimestamp(int(raw), BJT)
        except Exception:
            log("target 参数无法解析，改用默认目标")
    depth = int(os.environ.get("DEPTH_INPUT") or 0)
    log("现在 %s | 目标 %s | 深度 %d | 链 %s" % (now.strftime("%F %T"), target.strftime("%F %T %a"), depth, CHAIN))
    t_start = time.time()
    diag("启动 run=%s attempt=%s event=%s ref=%s" % (
        os.environ.get("GITHUB_RUN_ID", "local"),
        os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
        os.environ.get("GITHUB_EVENT_NAME", "-"),
        os.environ.get("GITHUB_REF_NAME", "-")))
    diag("参数 目标epoch=%d 目标北京=%s 距目标=%.0f分 本轮上限=%d分 guard=%s"
         % (int(target.timestamp()), target.astimezone(BJT).strftime("%F %T %a"),
            (target.timestamp() - time.time()) / 60, MAX_SLEEP // 60, GUARD))
    if depth > 4000:
        log("链条深度过大，主动停止")
        return

    deadline = time.time() + MAX_SLEEP
    beat = time.time()
    while True:
        left = target.timestamp() - time.time()
        if left <= 5:
            break
        if time.time() >= deadline:
            log("本轮睡满 %d 分钟，还剩 %.0f 分钟交给下一棒" % (MAX_SLEEP // 60, left / 60))
            break
        if time.time() - beat >= BEAT_SEC:
            beat = time.time()
            diag("心跳 已运行 %.0f 分 | 距目标 %.0f 分 | 距本轮上限 %.0f 分"
                 % ((time.time() - t_start) / 60, left / 60, (deadline - time.time()) / 60))
        time.sleep(min(60, max(5, left)))

    if GUARD:
        day = target.astimezone(BJT).strftime("%Y-%m-%d")
        ok = archive_exists(day)
        diag("哨兵目标日=%s 存档查询=%s" % (day, {True: "有", False: "无", None: "查不清"}[ok]))
        if ok is True:
            log("哨兵：%s 已有存档，不补发" % day)
        elif ok is False:
            log("哨兵：%s 无存档，补发一次" % day)
            post("https://api.github.com/repos/%s/actions/workflows/%s/dispatches" % (SIGNAL_REPO, SIGNAL_WF), {"ref": "main"})
            log("哨兵已补发")
        else:
            log("哨兵：存档查询失败，保守起见不补发（避免重复推送）")
        return

    offset = time.time() - target.timestamp()
    reached = -EARLY_GRACE <= offset <= LATE_GRACE
    log("醒来 %s | 相对目标 %+d 秒 | 可派发=%s" % (datetime.now(BJT).strftime("%F %T"), offset, reached))
    diag("判定 offset=%+.1f分 提前上限=60秒 迟到上限=%d分 结果=%s"
         % (offset / 60, LATE_GRACE // 60, reached))

    if not reached:
        # 换班 / 过期路径：顺手补一次「今天该发却没发」的漏
        try:
            catchup(datetime.now(BJT))
        except Exception as e:
            diag("补漏异常（不影响主流程）：%s" % e)

    if reached:
        diag("分支=到点派发")
        day_txt = target.astimezone(BJT).strftime("%Y-%m-%d")
        already = archive_exists(day_txt)
        diag("幂等检查 date=%s 存档=%s slot=%d chain=%s"
             % (day_txt, {True: "有", False: "无", None: "查不清"}[already], SLOT, CHAIN))
        skip, why = False, ""
        if already is True:
            skip, why = True, "今天已有存档"
        else:
            # 所有槽位都要查「信号是不是正在跑」：快兜底 08:52 与主链只差 2 分钟，
            # 主链正常时信号任务必然还在跑，靠这一步挡住，才不会重复推送。
            busy = signal_busy()
            diag("占用检查 信号任务在跑=%s" % {True: "是", False: "否", None: "查不清"}[busy])
            if busy is True:
                skip, why = True, "信号任务正在跑（不抢发）"
            elif busy is None and SLOT > 0:
                skip, why = True, "占用查不清（备份链保守跳过）"
        if skip:
            log("%s，跳过派发（防重复推送）" % why)
        else:
            post("https://api.github.com/repos/%s/actions/workflows/%s/dispatches" % (SIGNAL_REPO, SIGNAL_WF), {"ref": "main"})
            log("已派发信号任务")
            # 哨兵：复查是否真的发出去了。下限取「本棒目标 +25 分钟」，避免槽位靠后的链
            # 在信号任务还没跑完（实测 7~9 分钟）时就去复查、误判为漏发
            g = target.astimezone(BJT).replace(hour=GUARD_H, minute=GUARD_M, second=0, microsecond=0)
            g_min = target + timedelta(minutes=25)
            if g < g_min:
                g = g_min
            if g.timestamp() <= time.time() + 60:
                g = datetime.now(BJT) + timedelta(minutes=10)
            if post_soft("https://api.github.com/repos/%s/actions/workflows/%s/dispatches" % (CLOCK_REPO, CLOCK_WF),
                         {"ref": "main", "inputs": {"target": str(int(g.timestamp())), "depth": "0",
                                                    "chain": CHAIN + "g", "guard": "1"}}):
                log("哨兵已派出，目标 %s" % g.strftime("%F %T"))
            else:
                log("哨兵派出失败（不影响主链）")
        nxt = slot_shift(next_target(datetime.now(BJT) + timedelta(minutes=FIRE_WINDOW // 60 + 5)))
    elif target.timestamp() > time.time():
        diag("分支=换班 距目标还有 %.0f 分" % ((target.timestamp() - time.time()) / 60))
        nxt = target
    else:
        diag("分支=过期跳过")
        log("目标已过期 %.0f 分钟，超过补发容忍 %d 分钟，跳过" % (-offset / 60, LATE_GRACE // 60))
        nxt = slot_shift(next_target(datetime.now(BJT)))

    log("下一棒目标 %s" % nxt.strftime("%F %T %a"))
    ok = post_soft("https://api.github.com/repos/%s/actions/workflows/%s/dispatches" % (CLOCK_REPO, CLOCK_WF),
                   {"ref": "main", "inputs": {"target": str(int(nxt.timestamp())), "depth": str(depth + 1),
                                              "chain": CHAIN, "slot": str(SLOT)}})
    if ok:
        log("下一棒已派出")
    else:
        log("下一棒派出失败！本链可能断，等别的链补漏")
    diag("收尾 本棒总耗时 %.1f 分 | 下一棒目标 %s"
         % ((time.time() - t_start) / 60, nxt.strftime("%F %T %a")))


main()
