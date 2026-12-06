"""抖音网页版代搜 v2：按 STARBOX「市场调研 1：全站爆款与同行精准检索」设计。

v1（浏览器搜索.py）只能按相关度翻页；v2 加了：
  - 筛选：排序（综合 / 最多赞 / 最新）、发布时间（不限 / 1 / 7 / 180 天）、时长（短 <1 分 / 中 1–5 分 / 长 >5 分）
    做法：悬停「筛选」→ 点选项，和真人操作一样；拿到结果后再按时间、时长在本地复核一遍
  - 广告、带货、企业号打标，可 --去广告 去掉
  - 「大家还在搜」：汇总每条结果下面的搜索联想词（真实用户在搜的词）
  - 用户搜索：查同行账号的粉丝、获赞、简介、认证、是否在直播
  - --转文字 N：把前 N 条的视频下载到本地，用 转文字.py 转口播全文
  - 输出：CSV + 爆款对标表（Markdown）

用法（在 工具/ 目录下）：
  venv\\Scripts\\python.exe 浏览器搜索_v2.py login
  venv\\Scripts\\python.exe 浏览器搜索_v2.py video 养羊 --排序 最多赞 --时间 7 --条数 20 --去广告 --转文字 3
  venv\\Scripts\\python.exe 浏览器搜索_v2.py users 养羊 --条数 10

规矩：单独的 Chrome 用户目录；只读网页自己加载的数据，不伪造签名、不直接调接口；
翻页随机停 3–7 秒；遇到验证码停下等人拖（最多 2 分钟）；一次少搜几个词。
"""
import argparse
import csv
import json
import random
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlparse, parse_qs

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
PROJ = HERE.parent
PROFILE = HERE / "chrome-profile"
OUT_DIR = PROJ / "中间产物" / "搜索结果"
VIDEO_DIR = PROJ / "中间产物" / "收藏视频"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
PY = HERE / "venv" / "Scripts" / "python.exe"

SORT = {"综合": ("0", "综合排序"), "最多赞": ("1", "最多点赞"), "最新": ("2", "最新发布")}
TIME = {"不限": ("0", None), "1": ("1", "一天内"), "7": ("7", "一周内"), "180": ("180", "半年内")}
DUR = {"不限": ("", None), "短": ("0-1", "1分钟以下"), "中": ("1-5", "1-5分钟"), "长": ("5-10000", "5分钟以上")}
DUR_SEC = {"短": (0, 60), "中": (60, 300), "长": (300, 10 ** 9)}


def say(*a):
    print(*a, flush=True)


# ---------- 浏览器 ----------
def open_ctx(p):
    return p.chromium.launch_persistent_context(
        str(PROFILE), executable_path=CHROME, headless=False,
        viewport={"width": 1280, "height": 860}, locale="zh-CN",
        args=["--disable-blink-features=AutomationControlled"])


def logged_in(ctx):
    return any(c["name"] in ("sessionid", "sessionid_ss") and c["value"]
               for c in ctx.cookies("https://www.douyin.com"))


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


def human_pause(a=3, b=7):
    time.sleep(random.uniform(a, b))


def apply_filters(page, labels):
    """悬停「筛选」打开面板，依次点选项。labels 为空就不动。"""
    if not labels:
        return True
    try:
        btn = page.locator("text=筛选 >> visible=true").first
        box = btn.bounding_box(timeout=8000)
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    except Exception:
        x, y = 866, 80
    for lab in labels:
        page.mouse.move(700, 300)
        time.sleep(0.4)
        page.mouse.move(x, y, steps=8)
        time.sleep(1.2)
        try:
            el = page.locator(f"text={lab} >> visible=true").first
            el.hover(timeout=8000)
            el.click(timeout=8000)
        except Exception as e:
            say(f"点不到筛选项「{lab}」：{str(e)[:60]}")
            return False
        human_pause(2.5, 4.5)
    page.mouse.move(550, 500, steps=6)
    return True


# ---------- 数据整理 ----------
def find_awemes(obj, out):
    if isinstance(obj, dict):
        if "aweme_id" in obj and isinstance(obj.get("statistics"), dict):
            out.append(obj)
            return
        for v in obj.values():
            find_awemes(v, out)
    elif isinstance(obj, list):
        for v in obj:
            find_awemes(v, out)


def tags_of(a):
    """广告 / 带货 / 企业号 / 图文 标记。判断依据都来自页面数据里的字段。"""
    t = []
    au = a.get("author") or {}
    if a.get("is_ads") or a.get("raw_ad_data") or a.get("ad_aweme_source"):
        t.append("广告")
    if a.get("promotions") or any((x or {}).get("anchor_type") in (3, 18, 24, 31)  # 商品/小程序类锚点
                                   for x in (a.get("anchors") or [])) or a.get("anchor_info"):
        t.append("带货")
    if au.get("enterprise_verify_reason"):
        t.append("企业号")
    if a.get("images") or a.get("aweme_type") == 68:
        t.append("图文")
    return t


def suggest_of(a):
    sw = (a.get("suggest_words") or {}).get("suggest_words") or []
    return [w.get("word", "") for s in sw for w in (s.get("words") or []) if w.get("word")]


def row_of(a, kw):
    s = a.get("statistics") or {}
    au = a.get("author") or {}
    digg = s.get("digg_count") or 0
    collect = s.get("collect_count") or 0
    share = s.get("share_count") or 0
    ct = a.get("create_time") or 0
    dur_ms = (a.get("video") or {}).get("duration") or 0
    return {
        "关键词": kw, "作品ID": a.get("aweme_id"),
        "作者": au.get("nickname", ""), "作者粉丝": au.get("follower_count", ""),
        "标题": (a.get("desc") or "").replace("\n", " ").strip(),
        "发布": datetime.fromtimestamp(ct).strftime("%Y-%m-%d") if ct else "",
        "_ct": ct, "时长秒": round(dur_ms / 1000),
        "赞": digg, "评": s.get("comment_count", 0), "藏": collect, "转": share,
        "藏赞比": round(collect / digg, 2) if digg else "",
        "转赞比": round(share / digg, 2) if digg else "",
        "标记": "、".join(tags_of(a)),
        "链接": f"https://www.douyin.com/video/{a.get('aweme_id')}",
        "_play": ((a.get("video") or {}).get("play_addr") or {}).get("url_list") or [],
        "_suggest": suggest_of(a),
    }


def fmt_dur(sec):
    return f"{sec // 60}:{sec % 60:02d}"


# ---------- 视频搜索 ----------
def cmd_video(a):
    sort_v, sort_lab = SORT[a.排序]
    time_v, time_lab = TIME[a.时间]
    dur_v, dur_lab = DUR[a.时长]
    labels = []
    if a.排序 != "综合":
        labels.append(sort_lab)
    if time_lab:
        labels.append(time_lab)
    if dur_lab:
        labels.append(dur_lab)
    want = {"sort_type": sort_v, "publish_time": time_v}
    if dur_v:
        want["filter_duration"] = dur_v

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    got, seen = [], set()
    with sync_playwright() as p:
        ctx = open_ctx(p)
        if not logged_in(ctx):
            say("还没登录，请先运行：浏览器搜索_v2.py login")
            ctx.close()
            return 1
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def on_resp(r):
            if "/aweme/v1/web/search/item/" not in r.url:
                return
            q = {k: v[0] for k, v in parse_qs(urlparse(r.url).query).items()}
            if labels:
                if q.get("is_filter_search") != "1":
                    return
                for k, v in want.items():
                    if k == "filter_duration" or v not in ("0", ""):
                        if q.get(k, "") != v:
                            return
            try:
                items = []
                find_awemes(r.json(), items)
            except Exception:
                return
            for x in items:
                if x["aweme_id"] not in seen:
                    seen.add(x["aweme_id"])
                    got.append(x)

        page.on("response", on_resp)
        page.goto(f"https://www.douyin.com/search/{quote(a.keyword)}?type=video", wait_until="domcontentloaded")
        human_pause(5, 8)
        ok = wait_captcha(page) and apply_filters(page, labels)
        tries = 0
        while ok and len(got) < a.条数 * 1.6 and tries < 6:
            page.mouse.wheel(0, random.randint(2200, 3200))
            human_pause()
            ok = wait_captcha(page)
            tries += 1
        page.remove_listener("response", on_resp)

        rows = [row_of(x, a.keyword) for x in got]
        # 本地复核：时间、时长
        if time_v != "0":
            limit = time.time() - int(time_v) * 86400 - 3600
            rows = [r for r in rows if r["_ct"] >= limit]
        if a.时长 != "不限":
            lo, hi = DUR_SEC[a.时长]
            rows = [r for r in rows if lo <= r["时长秒"] < hi]
        if a.去广告:
            rows = [r for r in rows if "广告" not in r["标记"] and "带货" not in r["标记"]]
        if a.排序 == "最多赞":
            rows.sort(key=lambda r: r["赞"], reverse=True)
        elif a.排序 == "最新":
            rows.sort(key=lambda r: r["_ct"], reverse=True)
        rows = rows[: a.条数]
        for i, r in enumerate(rows, 1):
            r["排名"] = i

        # 转文字：下载前 N 条
        texts = {}
        if a.转文字 and rows:
            vdir = VIDEO_DIR / f"搜索_{a.keyword}_{stamp}"
            vdir.mkdir(parents=True, exist_ok=True)
            for r in rows[: a.转文字]:
                if "图文" in r["标记"] or not r["_play"]:
                    continue
                fn = vdir / f"{r['排名']:02d}_{r['作品ID']}.mp4"
                for u in r["_play"]:
                    try:
                        resp = ctx.request.get(u, headers={"Referer": "https://www.douyin.com/"}, timeout=90000)
                        if resp.ok and len(resp.body()) > 50000:
                            fn.write_bytes(resp.body())
                            break
                    except Exception:
                        continue
                say(("已下载 " if fn.exists() else "下载失败 ") + fn.name)
                human_pause(2, 4)
        ctx.close()

    if a.转文字 and rows:
        subprocess.run([str(PY), str(HERE / "转文字.py"), str(vdir)], check=False)
        for r in rows[: a.转文字]:
            t = vdir / f"{r['排名']:02d}_{r['作品ID']}.txt"
            if t.exists():
                texts[r["作品ID"]] = t

    if not rows:
        say("没拿到符合条件的结果（可能要验证、页面改版，或这个词 7 天内没新视频）")
        return 1

    # ---------- 写文件 ----------
    cond = f"排序{a.排序}_时间{a.时间}_时长{a.时长}" + ("_去广告" if a.去广告 else "")
    base = OUT_DIR / f"{stamp}_{a.keyword}_{cond}"
    cols = ["排名", "关键词", "作品ID", "作者", "作者粉丝", "标题", "发布", "时长秒", "赞", "评", "藏", "转",
            "藏赞比", "转赞比", "标记", "口播全文", "链接"]
    with open(f"{base}.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            r["口播全文"] = texts[r["作品ID"]].read_text(encoding="utf-8").replace("\n", "") if r["作品ID"] in texts else ""
            w.writerow(r)

    sug = Counter(w for r in rows for w in r["_suggest"])
    md = [f"# 爆款对标表：{a.keyword}", "",
          f"- 抓取时间：{datetime.now():%Y-%m-%d %H:%M}（抖音网页版，浏览器代搜）",
          f"- 条件：排序 {a.排序}｜发布时间 {'不限' if a.时间 == '不限' else a.时间 + ' 天内'}｜时长 {a.时长}"
          + ("｜已去掉广告和带货" if a.去广告 else ""),
          f"- 共 {len(rows)} 条；藏赞比＝收藏÷点赞，越高说明越「有用、想留着看」",
          "- 「选题角度」一列由 Claude 读标题和口播后填写", "",
          "| # | 标题 | 作者（粉丝） | 发布 | 时长 | 赞 | 藏 | 评 | 转 | 藏赞比 | 标记 | 选题角度 |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        title = r["标题"][:40].replace("|", "｜")
        md.append(f"| {r['排名']} | [{title}]({r['链接']}) | {r['作者']}（{r['作者粉丝']}） | {r['发布'][5:]} | "
                  f"{fmt_dur(r['时长秒'])} | {r['赞']} | {r['藏']} | {r['评']} | {r['转']} | {r['藏赞比']} | {r['标记']} |  |")
    if sug:
        md += ["", "## 大家还在搜（结果下方的搜索联想词，按出现次数）", "",
               "| 词 | 次数 |", "|---|---|"] + [f"| {w} | {n} |" for w, n in sug.most_common(30)]
    if texts:
        md += ["", "## 口播全文（本机转写，medium 模型，专有名词可能有错；标【没转】的是非普通话）", ""]
        for r in rows:
            if r["作品ID"] in texts:
                md += [f"### {r['排名']}. {r['标题'][:40]}", "", texts[r["作品ID"]].read_text(encoding="utf-8").strip(), ""]
    Path(f"{base}.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    say(f"「{a.keyword}」{len(rows)} 条 → {base}.md / .csv")
    return 0


# ---------- 用户搜索 ----------
def find_users(obj, out):
    if isinstance(obj, dict):
        ui = obj.get("user_info")
        if isinstance(ui, dict) and ui.get("nickname") is not None:
            out.append(ui)
            return
        for v in obj.values():
            find_users(v, out)
    elif isinstance(obj, list):
        for v in obj:
            find_users(v, out)


def cmd_users(a):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    got, seen = [], set()
    with sync_playwright() as p:
        ctx = open_ctx(p)
        if not logged_in(ctx):
            say("还没登录，请先运行：浏览器搜索_v2.py login")
            ctx.close()
            return 1
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def on_resp(r):
            if "/aweme/v1/web/" in r.url and "search" in r.url:
                try:
                    us = []
                    find_users(r.json(), us)
                except Exception:
                    return
                for u in us:
                    k = u.get("uid") or u.get("sec_uid") or u.get("nickname")
                    if k not in seen:
                        seen.add(k)
                        got.append(u)

        page.on("response", on_resp)
        page.goto(f"https://www.douyin.com/search/{quote(a.keyword)}?type=user", wait_until="domcontentloaded")
        human_pause(5, 8)
        ok = wait_captcha(page)
        tries = 0
        while ok and len(got) < a.条数 and tries < 3:
            page.mouse.wheel(0, random.randint(1800, 2600))
            human_pause()
            ok = wait_captcha(page)
            tries += 1
        ctx.close()

    rows = []
    for u in got[: a.条数]:
        rows.append({
            "昵称": u.get("nickname", ""), "抖音号": u.get("unique_id") or u.get("short_id", ""),
            "粉丝": u.get("follower_count", ""), "关注": u.get("following_count", ""),
            "获赞": u.get("total_favorited", ""), "作品数": u.get("aweme_count", ""),
            "认证": u.get("custom_verify") or u.get("enterprise_verify_reason") or "",
            "企业号": "是" if u.get("enterprise_verify_reason") else "",
            "在直播": "是" if (u.get("live_status") == 1 or (u.get("room_id") or 0) > 0) else "",
            "简介": (u.get("signature") or "").replace("\n", " "),
            "主页": f"https://www.douyin.com/user/{u.get('sec_uid')}" if u.get("sec_uid") else "",
        })
    if not rows:
        say("没拿到用户结果")
        return 1
    base = OUT_DIR / f"{stamp}_用户_{a.keyword}"
    with open(f"{base}.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    say(f"用户「{a.keyword}」{len(rows)} 个 → {base}.csv")
    return 0


def cmd_login():
    with sync_playwright() as p:
        ctx = open_ctx(p)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.douyin.com/", wait_until="domcontentloaded")
        if not logged_in(ctx):
            say("请在弹出的 Chrome 里点「登录」，用抖音 App 扫码（最多等 5 分钟）")
            for _ in range(150):
                time.sleep(2)
                if logged_in(ctx):
                    break
        say("已登录" if logged_in(ctx) else "5 分钟内没检测到登录")
        time.sleep(2)
        ctx.close()


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login")
    v = sub.add_parser("video")
    v.add_argument("keyword")
    v.add_argument("--排序", choices=list(SORT), default="最多赞")
    v.add_argument("--时间", choices=list(TIME), default="7")
    v.add_argument("--时长", choices=list(DUR), default="不限")
    v.add_argument("--条数", type=int, default=20)
    v.add_argument("--去广告", action="store_true")
    v.add_argument("--转文字", type=int, default=0, help="前 N 条下载并转口播全文，0＝不转")
    u = sub.add_parser("users")
    u.add_argument("keyword")
    u.add_argument("--条数", type=int, default=10)
    a = ap.parse_args()
    if a.cmd == "login":
        cmd_login()
        return 0
    if a.cmd == "video":
        a.条数 = max(1, min(a.条数, 50))
        a.转文字 = max(0, min(a.转文字, 5))
        return cmd_video(a)
    return cmd_users(a)


if __name__ == "__main__":
    sys.exit(main())
