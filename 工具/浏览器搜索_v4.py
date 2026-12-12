"""抖音网页版代搜 v4（2026-12-12）：比 v3 只多一个 --翻页（默认 6，和 v3 一样），条数上限放到 150，
给 场景调研.py 数「近 N 天搜到多少条」用；翻到上限还在出新结果的，a.到顶 记为 True。其余同 v3。

v3：按 STARBOX「市场调研 1：全站爆款与同行精准检索」设计。

v3（2026-12-06）比 v2 多：被去掉的条目单列并写原因；去广告的判断依据写进表里；
转写完默认删 mp4（--留视频 保留）；一次搜多个词并出合并表；顺带存抖音热榜。


v1（浏览器搜索.py）只能按相关度翻页；v2 加了：
  - 筛选：排序（综合 / 最多赞 / 最新）、发布时间（不限 / 1 / 7 / 180 天）、时长（短 <1 分 / 中 1–5 分 / 长 >5 分）
    做法：悬停「筛选」→ 点选项，和真人操作一样；拿到结果后再按时间、时长在本地复核一遍
  - 广告、带货、企业号打标，可 --去广告 去掉
  - 「大家还在搜」：汇总每条结果下面的搜索联想词（真实用户在搜的词）
  - 用户搜索：查同行账号的粉丝、获赞、简介、认证、是否在直播
  - --转文字 N：把前 N 条的视频下载到本地，用 转文字.py 转口播全文
  - 输出：CSV + 爆款对标表（Markdown）

用法（在 工具/ 目录下）：
  venv\\Scripts\\python.exe 浏览器搜索_v3.py login
  venv\\Scripts\\python.exe 浏览器搜索_v3.py video 养羊 育肥羊 --排序 最多赞 --时间 7 --条数 20 --去广告 --转文字 3
  venv\\Scripts\\python.exe 浏览器搜索_v3.py users 养羊 --条数 10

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
            cands = page.locator(f"text=\"{lab}\" >> visible=true")
            el = cands.first
            for i in range(min(cands.count(), 8)):
                bb = cands.nth(i).bounding_box()
                if bb and bb["x"] >= 860:  # 筛选面板在页面右侧，避开卡片里同名文字
                    el = cands.nth(i)
                    break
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
    """广告 / 带货 / 企业号 / 图文 标记，同时返回判断依据（哪个字段触发的），方便核对。"""
    t, why = [], []
    au = a.get("author") or {}
    ad_keys = [k for k in ("is_ads", "raw_ad_data", "ad_aweme_source") if a.get(k)]
    if ad_keys:
        t.append("广告")
        why.append("广告字段:" + "/".join(ad_keys))
    sell = []
    if a.get("promotions"):
        sell.append("商品橱窗(promotions)")
    for x in (a.get("anchors") or []):
        x = x or {}
        if x.get("anchor_type") in (3, 18, 24, 31):  # 推测为商品/小程序类锚点，未完全核实
            sell.append(f"锚点{x.get('anchor_type')}:{(x.get('keyword') or x.get('title') or '')[:12]}")
    ai = a.get("anchor_info") or {}
    if ai:
        # 12-06 实测：anchor_info 标题为空的是普通 vlog，不算带货；只记下来，方便以后核对类型
        why.append(f"挂件anchor_info(type={ai.get('type')},{str(ai.get('title') or ai.get('keyword') or '')[:12]})")
        if ai.get("title") or ai.get("keyword"):
            sell.append("挂件有标题")
    if sell:
        t.append("带货")
        why += sell
    if au.get("enterprise_verify_reason"):
        t.append("企业号")
        why.append("企业认证:" + au.get("enterprise_verify_reason", "")[:12])
    if a.get("images") or a.get("aweme_type") == 68:
        t.append("图文")
    return t, why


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
        "标记": "、".join(tags_of(a)[0]),
        "依据": "；".join(tags_of(a)[1]),
        "链接": f"https://www.douyin.com/video/{a.get('aweme_id')}",
        "_play": ((a.get("video") or {}).get("play_addr") or {}).get("url_list") or [],
        "_suggest": suggest_of(a),
        "_imgs": [(im.get("url_list") or []) for im in (a.get("images") or [])],
        "图片数": len(a.get("images") or []),
    }


def fmt_dur(sec):
    return f"{sec // 60}:{sec % 60:02d}"


# ---------- 视频搜索 ----------
def video_one(a, hot):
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
    tuwen = a.形式 == "图文"
    if tuwen:
        # 「内容形式」只在「综合」页签的筛选里有；选图文后数据走 general/search/single，条件在 filter_selected 里
        labels.append("图文")
        want = {"sort_type": sort_v, "publish_time": time_v, "content_type": "2"}

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    got, seen = [], set()
    with sync_playwright() as p:
        ctx = open_ctx(p)
        if not logged_in(ctx):
            say("还没登录，请先运行：浏览器搜索_v3.py login")
            ctx.close()
            return 1
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def on_resp(r):
            if "/aweme/v1/web/hot/search/list/" in r.url and not hot:
                try:
                    for w in (r.json().get("data") or {}).get("word_list") or []:
                        hot.append({"排名": w.get("position", ""), "热词": w.get("word", ""), "热度": w.get("hot_value", "")})
                except Exception:
                    pass
                return
            api = "/aweme/v1/web/general/search/single/" if tuwen else "/aweme/v1/web/search/item/"
            if api not in r.url:
                return
            q = {k: v[0] for k, v in parse_qs(urlparse(r.url).query).items()}
            if tuwen:
                try:
                    q.update({k: str(v) for k, v in json.loads(q.get("filter_selected") or "{}").items()})
                except Exception:
                    return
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
        page.goto(f"https://www.douyin.com/search/{quote(a.keyword)}?type={'general' if tuwen else 'video'}",
                  wait_until="domcontentloaded")
        human_pause(5, 8)
        ok = wait_captcha(page) and apply_filters(page, labels)
        tries, stale, last = 0, 0, 0
        max_pages = getattr(a, "翻页", 6)
        while ok and len(got) < a.条数 * 1.6 and tries < max_pages:
            page.mouse.wheel(0, random.randint(2200, 3200))
            page.wait_for_timeout(random.uniform(3000, 7000))  # 用 wait_for_timeout 才收得到网络事件
            ok = wait_captcha(page)
            tries += 1
            stale = stale + 1 if len(got) == last else 0
            last = len(got)
            if stale >= 3:  # 连翻 3 屏没新结果，说明到底了
                break
        a.到顶 = ok and stale < 3 and tries >= max_pages
        page.wait_for_timeout(1500)  # 让最后几个网络事件进来（同步模式 time.sleep 期间收不到事件）
        page.remove_listener("response", on_resp)

        rows = [row_of(x, a.keyword) for x in got]
        removed = []

        def drop(cond, why):
            nonlocal rows
            keep = []
            for r in rows:
                if cond(r):
                    r["去掉原因"] = why
                    removed.append(r)
                else:
                    keep.append(r)
            rows = keep

        # 本地复核：时间、时长
        if time_v != "0":
            limit = time.time() - int(time_v) * 86400 - 3600
            drop(lambda r: r["_ct"] < limit, f"超过 {time_v} 天")
        if a.时长 != "不限":
            lo, hi = DUR_SEC[a.时长]
            drop(lambda r: not (lo <= r["时长秒"] < hi), f"时长不在「{a.时长}」范围")
        if tuwen:
            drop(lambda r: "图文" not in r["标记"], "不是图文")
        elif a.形式 == "视频":
            drop(lambda r: "图文" in r["标记"], "是图文")
        if a.去广告:
            drop(lambda r: "广告" in r["标记"] or "带货" in r["标记"], "广告/带货")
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
                if "图文" in r["标记"]:
                    d = vdir / f"{r['排名']:02d}_{r['作品ID']}"
                    d.mkdir(exist_ok=True)
                    n = 0
                    for k, urls in enumerate(r["_imgs"], 1):
                        for u in urls:
                            try:
                                resp = ctx.request.get(u, headers={"Referer": "https://www.douyin.com/"}, timeout=60000)
                                if resp.ok and len(resp.body()) > 3000:
                                    (d / f"{k:02d}.jpg").write_bytes(resp.body())
                                    n += 1
                                    break
                            except Exception:
                                continue
                    say(f"已下载图文 {d.name}：{n}/{len(r['_imgs'])} 张")
                    human_pause(2, 4)
                    continue
                if not r["_play"]:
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
        if any(p.suffix == ".mp4" for p in vdir.iterdir()):
            subprocess.run([str(PY), str(HERE / "转文字.py"), str(vdir)], check=False)
        if any(p.is_dir() for p in vdir.iterdir()):
            subprocess.run([str(PY), str(HERE / "图文转文字.py"), str(vdir)] + (["--留图"] if a.留视频 else []), check=False)
        for r in rows[: a.转文字]:
            t = vdir / f"{r['排名']:02d}_{r['作品ID']}.txt"
            if t.exists():
                texts[r["作品ID"]] = t
                mp4 = t.with_suffix(".mp4")
                if not a.留视频 and mp4.exists():
                    mp4.unlink()

    if not rows:
        say(f"「{a.keyword}」没拿到符合条件的结果（可能要验证、页面改版，或这个词这段时间没新视频）")
        return []

    # ---------- 写文件 ----------
    cond = (f"排序{a.排序}_时间{a.时间}_" + ("图文" if tuwen else f"时长{a.时长}")
            + ("_只视频" if a.形式 == "视频" else "") + ("_去广告" if a.去广告 else ""))
    base = OUT_DIR / f"{stamp}_{a.keyword}_{cond}"
    cols = ["排名", "关键词", "作品ID", "作者", "作者粉丝", "标题", "发布", "时长秒", "赞", "评", "藏", "转",
            "藏赞比", "转赞比", "图片数", "标记", "依据", "口播全文", "链接"]
    with open(f"{base}.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            r["口播全文"] = texts[r["作品ID"]].read_text(encoding="utf-8").replace("\n", "") if r["作品ID"] in texts else ""
            w.writerow(r)

    sug = Counter(w for r in rows for w in r["_suggest"])
    md = [f"# 爆款对标表：{a.keyword}", "",
          f"- 抓取时间：{datetime.now():%Y-%m-%d %H:%M}（抖音网页版，浏览器代搜）",
          f"- 条件：排序 {a.排序}｜发布时间 {'不限' if a.时间 == '不限' else a.时间 + ' 天内'}｜"
          + ("内容形式 图文" if tuwen else f"时长 {a.时长}" + ("｜只要视频" if a.形式 == "视频" else ""))
          + ("｜已去掉广告和带货" if a.去广告 else ""),
          f"- 共 {len(rows)} 条；藏赞比＝收藏÷点赞，越高说明越「有用、想留着看」",
          "- 「选题角度」一列由 Claude 读标题和口播后填写"]
    if tuwen:
        md.append("- 图文走「综合」页，网页不给作者粉丝数，显示为 —；需要粉丝数就用 users 搜作者名")
    md += ["",
          "| # | 标题 | 作者（粉丝） | 发布 | 时长 | 赞 | 藏 | 评 | 转 | 藏赞比 | 标记 | 选题角度 |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        title = r["标题"][:40].replace("|", "｜")
        md.append(f"| {r['排名']} | [{title}]({r['链接']}) | {r['作者']}（{r['作者粉丝'] or '—'}） | {r['发布'][5:]} | "
                  f"{(str(r['图片数']) + '图') if '图文' in r['标记'] else fmt_dur(r['时长秒'])} | {r['赞']} | {r['藏']} | {r['评']} | {r['转']} | {r['藏赞比']} | {r['标记']} |  |")
    if removed:
        md += ["", f"## 被去掉的 {len(removed)} 条（要放回来就跟 Claude 说）", "",
               "| 标题 | 作者 | 发布 | 赞 | 藏 | 去掉原因 | 依据 |", "|---|---|---|---|---|---|---|"]
        for r in sorted(removed, key=lambda r: r["赞"], reverse=True)[:30]:
            md.append(f"| [{r['标题'][:30].replace('|', '｜')}]({r['链接']}) | {r['作者']} | {r['发布'][5:]} | "
                      f"{r['赞']} | {r['藏']} | {r['去掉原因']} | {r.get('依据', '')} |")
    if sug:
        md += ["", "## 大家还在搜（结果下方的搜索联想词，按出现次数）", "",
               "| 词 | 次数 |", "|---|---|"] + [f"| {w} | {n} |" for w, n in sug.most_common(30)]
    if texts:
        md += ["", "## 口播全文 / 图文文字（视频：本机转写 medium 模型；图文：本机 OCR 读图。专有名词可能有错；标【没转】的是非普通话）", ""]
        for r in rows:
            if r["作品ID"] in texts:
                md += [f"### {r['排名']}. {r['标题'][:40]}", "", texts[r["作品ID"]].read_text(encoding="utf-8").strip(), ""]
    Path(f"{base}.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    say(f"「{a.keyword}」{len(rows)} 条（另去掉 {len(removed)} 条）→ {base}.md / .csv")
    return rows


def cmd_video(a):
    hot, allrows = [], []
    kws = a.keywords
    for i, kw in enumerate(kws):
        a.keyword = kw
        allrows += video_one(a, hot)
        if i < len(kws) - 1:
            time.sleep(random.uniform(8, 15))
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    if hot:
        with open(OUT_DIR / f"{stamp}_抖音热榜.csv", "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["排名", "热词", "热度"])
            w.writeheader()
            w.writerows(hot)
        say(f"热榜 {len(hot)} 条 → {stamp}_抖音热榜.csv")
    if len(kws) > 1 and allrows:
        seen, merged = set(), []
        for r in sorted(allrows, key=lambda r: r["赞"], reverse=True):
            if r["作品ID"] not in seen:
                seen.add(r["作品ID"])
                merged.append(r)
        cols = ["关键词", "作品ID", "作者", "作者粉丝", "标题", "发布", "时长秒", "赞", "评", "藏", "转",
                "藏赞比", "转赞比", "标记", "口播全文", "链接"]
        fn = OUT_DIR / f"{stamp}_合并_{'+'.join(kws)}.csv"
        with open(fn, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(merged)
        say(f"合并 {len(merged)} 条（去重）→ {fn.name}")
    return 0 if allrows else 1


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
            say("还没登录，请先运行：浏览器搜索_v3.py login")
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
            "在直播": "是" if (u.get("live_status") == 1 or (u.get("room_id") or 0) > 0
                             or bool(u.get("room_data")) or str(u.get("room_id_str") or "0") not in ("", "0")) else "",
            "直播字段": f"live_status={u.get('live_status')} room_id={u.get('room_id')} room_data={'有' if u.get('room_data') else '无'}",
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
    v.add_argument("keywords", nargs="+", help="一个或多个关键词，建议一次不超过 3 个")
    v.add_argument("--排序", choices=list(SORT), default="最多赞")
    v.add_argument("--时间", choices=list(TIME), default="7")
    v.add_argument("--时长", choices=list(DUR), default="不限")
    v.add_argument("--条数", type=int, default=20)
    v.add_argument("--去广告", action="store_true")
    v.add_argument("--转文字", type=int, default=0, help="前 N 条下载并转口播全文，0＝不转")
    v.add_argument("--留视频", action="store_true", help="转写后保留 mp4 / 图片（默认删掉，只留文字）")
    v.add_argument("--形式", choices=["不限", "视频", "图文"], default="不限",
                   help="图文：走「综合」页的内容形式筛选，前 N 条用 OCR 读图片文字；时长筛选对图文不起作用")
    v.add_argument("--翻页", type=int, default=6, help="最多往下翻几屏（v3 固定 6）；数条数用 15")
    u = sub.add_parser("users")
    u.add_argument("keyword")
    u.add_argument("--条数", type=int, default=10)
    a = ap.parse_args()
    if a.cmd == "login":
        cmd_login()
        return 0
    if a.cmd == "video":
        a.条数 = max(1, min(a.条数, 150))
        a.翻页 = max(1, min(a.翻页, 30))
        a.转文字 = max(0, min(a.转文字, 5))
        if a.形式 == "图文" and a.时长 != "不限":
            say("图文没有时长，--时长 改回不限")
            a.时长 = "不限"
        a.keywords = a.keywords[:5]
        return cmd_video(a)
    return cmd_users(a)


if __name__ == "__main__":
    sys.exit(main())
