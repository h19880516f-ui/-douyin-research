"""读抖音视频的评论区原话（网页版，浏览器代读）。替代已下线的 comment list / reply-list。

用法（在 工具/ 目录下）：
  venv\\Scripts\\python.exe 浏览器评论.py 7714317359993083882 7714685296588447089
  venv\\Scripts\\python.exe 浏览器评论.py --来自 ..\\中间产物\\搜索结果\\xxx.csv --前 3
可选：--上限 200（每条最多读多少一级评论） --展开 5（展开几条评论的回复）

输出：中间产物/评论区/日期_时间/<作品ID>.csv（一级 + 回复），以及 汇总.md（按赞排，去掉纯表情和 3 字以下）
规矩：同 浏览器搜索_v2.py —— 单独 Chrome 用户目录；只读网页自己加载的数据；翻页随机停；遇验证码停下等人。
"""
import argparse
import csv
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
PROJ = HERE.parent
PROFILE = HERE / "chrome-profile"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
EMOJI = re.compile(r"\[[^\[\]]{1,8}\]")


def say(*a):
    print(*a, flush=True)


def captcha_on(page):
    for sel in ("#captcha_container", ".captcha_verify_container", "iframe[src*='verify']"):
        try:
            if page.locator(f"{sel} >> visible=true").count() > 0:
                return True
        except Exception:
            pass
    return False


def wait_captcha(page):
    if not captcha_on(page):
        return True
    say("出现验证码，请在弹出的浏览器里手动拖一下（最多等 2 分钟）")
    for _ in range(60):
        time.sleep(2)
        if not captcha_on(page):
            say("验证已通过，继续")
            return True
    say("验证没完成，停止")
    return False


def clean(t):
    return EMOJI.sub("", t or "").strip()


def to_row(c, vid, level, parent=""):
    ct = c.get("create_time") or 0
    return {
        "作品ID": vid, "层级": level, "评论ID": c.get("cid", ""), "回复的评论ID": parent,
        "原话": (c.get("text") or "").replace("\n", " "), "赞": c.get("digg_count", 0),
        "回复数": c.get("reply_comment_total", 0) if level == "一级" else "",
        "IP属地": c.get("ip_label", ""), "作者赞过": "是" if c.get("is_author_digged") else "",
        "时间": datetime.fromtimestamp(ct).strftime("%Y-%m-%d %H:%M") if ct else "",
    }


def read_one(page, vid, limit, expand):
    top, replies, state = {}, {}, {"total": None, "more": 1}

    def on_resp(r):
        if "/aweme/v1/web/comment/list/" not in r.url:
            return
        try:
            b = r.json()
        except Exception:
            return
        is_reply = "/comment/list/reply/" in r.url
        for c in b.get("comments") or []:
            if is_reply:
                replies[c.get("cid")] = c
            else:
                top[c.get("cid")] = c
        if not is_reply:
            state["total"] = b.get("total")
            state["more"] = b.get("has_more")

    page.on("response", on_resp)
    page.goto(f"https://www.douyin.com/video/{vid}", wait_until="domcontentloaded")
    time.sleep(random.uniform(6, 9))
    ok = wait_captcha(page)
    stall = 0
    while ok and state["more"] and len(top) < limit and stall < 3:
        n0 = len(top)
        page.mouse.move(1050, random.randint(420, 600))
        page.mouse.wheel(0, random.randint(2000, 2800))
        time.sleep(random.uniform(3, 6))
        ok = wait_captcha(page)
        stall = stall + 1 if len(top) == n0 else 0
    # 展开回复：按页面上出现的「展开 N 条回复」依次点，最多 expand 个
    done = 0
    if ok and expand:
        page.mouse.wheel(0, -20000)
        time.sleep(2)
        for _ in range(expand * 3):
            if done >= expand:
                break
            btns = page.locator("text=/展开\\d+条回复/ >> visible=true")
            if btns.count() == 0:
                page.mouse.move(1050, 500)
                page.mouse.wheel(0, 1500)
                time.sleep(2)
                continue
            try:
                btns.first.click(timeout=5000)
                done += 1
                time.sleep(random.uniform(2.5, 4.5))
            except Exception:
                page.mouse.wheel(0, 800)
                time.sleep(1.5)
    page.wait_for_timeout(1500)  # 让最后几个网络事件进来（同步模式 time.sleep 期间收不到事件）
    page.remove_listener("response", on_resp)

    rows = [to_row(c, vid, "一级") for c in top.values()]
    rows.sort(key=lambda r: r["赞"], reverse=True)
    for c in replies.values():
        rows.append(to_row(c, vid, "回复", c.get("reply_id", "")))
    return rows, state["total"], ok


def ids_from_csv(path, n):
    with open(path, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    return [(r["作品ID"], r.get("标题", "")[:30]) for r in rows[:n]]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ids", nargs="*")
    ap.add_argument("--来自", help="浏览器搜索_v2 出的 csv")
    ap.add_argument("--前", type=int, default=3)
    ap.add_argument("--上限", type=int, default=200)
    ap.add_argument("--展开", type=int, default=5)
    a = ap.parse_args()
    targets = [(i, "") for i in a.ids]
    if a.来自:
        targets += ids_from_csv(a.来自, a.前)
    if not targets:
        say("没给作品 ID")
        return 1
    out_dir = PROJ / "中间产物" / "评论区" / datetime.now().strftime("%Y-%m-%d_%H%M")
    out_dir.mkdir(parents=True, exist_ok=True)
    md = ["# 评论区原话汇总", "", f"- 抓取：{datetime.now():%Y-%m-%d %H:%M}，抖音网页版浏览器代读",
          "- 下面只列一级评论里去掉表情后 ≥3 个字的，按赞排；完整数据（含回复）见同目录 csv", ""]
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE), executable_path=CHROME, headless=False,
            viewport={"width": 1280, "height": 860}, locale="zh-CN",
            args=["--disable-blink-features=AutomationControlled"])
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        for k, (vid, title) in enumerate(targets):
            rows, total, ok = read_one(page, vid, a.上限, a.展开)
            n1 = sum(1 for r in rows if r["层级"] == "一级")
            n2 = len(rows) - n1
            with open(out_dir / f"{vid}.csv", "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["作品ID"])
                w.writeheader()
                w.writerows(rows)
            say(f"{vid}：显示总数 {total}，读到一级 {n1}、回复 {n2}")
            good = [r for r in rows if r["层级"] == "一级" and len(clean(r["原话"])) >= 3]
            md += [f"## {title or vid}", "",
                   f"[视频](https://www.douyin.com/video/{vid})｜显示总数 {total}｜读到一级 {n1}、回复 {n2}｜有内容的 {len(good)}", ""]
            for r in good[:40]:
                line = f"- 「{r['原话']}」（{r['赞']} 赞"
                line += f"，{r['回复数']} 回复" if r["回复数"] else ""
                line += f"，{r['IP属地']}）" if r["IP属地"] else "）"
                md.append(line)
                for rp in rows:
                    if rp["层级"] == "回复" and rp["回复的评论ID"] == r["评论ID"] and len(clean(rp["原话"])) >= 2:
                        md.append(f"  - ↳「{rp['原话']}」（{rp['赞']} 赞）")
            md.append("")
            if not ok:
                break
            if k < len(targets) - 1:
                time.sleep(random.uniform(8, 15))
        ctx.close()
    (out_dir / "汇总.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    say(f"汇总 → {out_dir / '汇总.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
