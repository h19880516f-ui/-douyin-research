"""拉自己的抖音收藏 → 追加进收藏库（等 Claude 粗分类）→ 没有口播的下载转写。

用法（在 工具/ 目录下）：
  venv\\Scripts\\python.exe 收藏转写.py --天 7            # 拉最近 7 天收藏，新条目进收藏库，并转写
  venv\\Scripts\\python.exe 收藏转写.py --天 7 --不转      # 只拉、只入库
  venv\\Scripts\\python.exe 收藏转写.py --只转 7709796951717432639   # 只转写指定作品

- 收藏列表走官方 CLI（cli/douyin-open-cli.exe，要先登录，约 6 小时过期）
- 下载走浏览器（chrome-profile，打开视频页读网页加载的视频地址）
- 改收藏库前先备份到 中间产物/收藏库备份/
- 新条目「粗分类」留空、备注写「待粗分类」，由 Claude 按在做的项目补
- 口播全文存 中间产物/收藏视频/收藏/<作品ID>.txt，收藏库里写「有（路径）」；默认转完删 mp4
"""
import argparse
import csv
import json
import random
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJ = HERE.parent
CLI = HERE / "cli" / "douyin-open-cli.exe"
PY = HERE / "venv" / "Scripts" / "python.exe"
LIB = PROJ / "中间产物" / "收藏库.csv"
BAK = PROJ / "中间产物" / "收藏库备份"
VDIR = PROJ / "中间产物" / "收藏视频" / "收藏"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
COLS = ["作品ID", "作者", "标题", "粗分类", "对应项目", "收藏于", "发布", "赞", "评", "藏", "转", "口播全文", "评论区", "备注"]
NEED_TEXT = ("", "接口不可用")


def say(*a):
    print(*a, flush=True)


def cli(args):
    r = subprocess.run([str(CLI)] + args, capture_output=True)
    try:
        return json.loads(r.stdout.decode("utf-8", "replace"))
    except Exception:
        return {"ok": False, "error": {"code": "BAD_OUTPUT", "message": r.stdout[:200]}}


def pull_favorites(days):
    now_us = int(time.time() * 1_000_000)
    min_us = now_us - days * 86400 * 1_000_000
    max_us, items = now_us, []
    for _ in range(10):
        j = cli(["user", "favorites", "--count", "30", "--max-time", str(max_us), "--min-time", str(min_us)])
        if not j.get("ok"):
            e = j.get("error") or {}
            if e.get("code") == "AUTH_REQUIRED" or "AUTH" in str(e.get("code")):
                say("CLI 登录过期了，请先扫码登录（让 Claude 跑 auth login --begin）")
            else:
                say(f"拉收藏失败：{e.get('code')} {str(e.get('message'))[:80]}")
            return None, None
        d = (j.get("data") or {}).get("data") or {}
        for it in d.get("Items") or []:
            items.append(it)
        if not d.get("HasMore") or not d.get("Cursor"):
            break
        max_us = int(d["Cursor"])
        time.sleep(1)
    rng = f"{datetime.fromtimestamp(min_us / 1e6):%m-%d}~{datetime.fromtimestamp(now_us / 1e6):%m-%d}"
    return items, rng


def to_row(it, rng):
    b = (it.get("ItemInfo") or {}).get("BaseInfo") or {}
    s = (it.get("ItemInfo") or {}).get("StatisticsInfo") or {}
    users = it.get("RelatedUserInfo") or {}
    nick = ""
    for u in users.values():
        nick = ((u or {}).get("BaseInfo") or {}).get("Nickname", "") or nick
    ct = b.get("CreateTime") or 0
    return {"作品ID": str(b.get("Id")), "作者": nick, "标题": (b.get("ItemTitle") or b.get("Desc") or "").replace("\n", " "),
            "粗分类": "", "对应项目": "", "收藏于": rng,
            "发布": datetime.fromtimestamp(ct).strftime("%Y-%m-%d") if ct else "",
            "赞": s.get("DiggCountI64", ""), "评": s.get("CommentCountI64", ""), "藏": s.get("CollectCount", ""),
            "转": s.get("ShareCountI64", ""), "口播全文": "", "评论区": "未拉", "备注": "待粗分类"}


def load_lib():
    if not LIB.exists():
        return []
    with open(LIB, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def save_lib(rows):
    BAK.mkdir(parents=True, exist_ok=True)
    if LIB.exists():
        shutil.copy2(LIB, BAK / f"收藏库_{datetime.now():%Y%m%d_%H%M%S}.csv")
    with open(LIB, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS, extrasaction="ignore", quoting=csv.QUOTE_ALL)
        w.writeheader()
        w.writerows(rows)


def download(ids):
    from playwright.sync_api import sync_playwright
    VDIR.mkdir(parents=True, exist_ok=True)
    ok_ids = []
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(HERE / "chrome-profile"), executable_path=CHROME, headless=False,
            viewport={"width": 1280, "height": 860}, locale="zh-CN",
            args=["--disable-blink-features=AutomationControlled"])
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        for vid in ids:
            urls, media = [], []

            def on_resp(r):
                if "/aweme/v1/web/aweme/detail/" in r.url:
                    try:
                        v = ((r.json().get("aweme_detail") or {}).get("video") or {})
                        urls.extend((v.get("play_addr") or {}).get("url_list") or [])
                    except Exception:
                        pass
                elif "douyinvod.com" in r.url and "video/mp4" in r.headers.get("content-type", ""):
                    media.append(r.url)  # 播放器自己加载的视频流，作后备

            page.on("response", on_resp)
            page.goto(f"https://www.douyin.com/video/{vid}", wait_until="domcontentloaded")
            # 详情请求在视频开始播放后才来，最多等 20 秒
            # 注意：同步模式下 time.sleep 期间收不到网络事件，必须用 page.wait_for_timeout
            for _ in range(20):
                page.wait_for_timeout(1000)
                if urls:
                    break
            page.wait_for_timeout(random.uniform(1000, 3000))
            page.remove_listener("response", on_resp)
            urls += list(dict.fromkeys(media))
            fn = VDIR / f"{vid}.mp4"
            tried = []
            for u in urls:
                try:
                    resp = ctx.request.get(u, headers={"Referer": "https://www.douyin.com/"}, timeout=90000)
                    size = len(resp.body()) if resp.ok else 0
                    tried.append(f"{resp.status}/{size}")
                    if resp.ok and size > 50000:
                        fn.write_bytes(resp.body())
                        break
                except Exception as e:
                    tried.append(f"err:{str(e)[:40]}")
                    continue
            if not fn.exists():
                say(f"  找到地址 {len(urls)} 个，尝试结果：{tried[:4]}")
                shot = PROJ / "中间产物" / "实测记录" / f"收藏下载失败_{vid}.png"
                shot.parent.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(shot))
            if fn.exists():
                ok_ids.append(vid)
                say(f"已下载 {vid}")
            else:
                say(f"下载失败 {vid}（可能是图文、已删除或作者关了下载）")
            time.sleep(random.uniform(3, 6))
        ctx.close()
    return ok_ids


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--天", type=int, default=7)
    ap.add_argument("--不转", action="store_true")
    ap.add_argument("--只转", nargs="*", default=None)
    ap.add_argument("--留视频", action="store_true")
    a = ap.parse_args()

    lib = load_lib()
    known = {r["作品ID"] for r in lib}
    changed = False
    if a.只转 is None:
        items, rng = pull_favorites(a.天)
        if items is None:
            return 2
        new = [to_row(it, rng) for it in items]
        new = [r for r in new if r["作品ID"] not in known]
        say(f"最近 {a.天} 天收藏 {len(items)} 条，其中新的 {len(new)} 条")
        if new:
            lib += new
            changed = True
        targets = [r["作品ID"] for r in lib if r["口播全文"] in NEED_TEXT] if not a.不转 else []
    else:
        targets = a.只转
    if changed:
        save_lib(lib)
        say(f"收藏库已更新（旧版备份在 收藏库备份/）")

    if targets:
        got = download(targets)
        if got:
            subprocess.run([str(PY), str(HERE / "转文字.py"), str(VDIR)], check=False)
        by_id = {r["作品ID"]: r for r in lib}
        for vid in targets:
            t = VDIR / f"{vid}.txt"
            r = by_id.get(vid)
            if not t.exists() or r is None:
                continue
            head = t.read_text(encoding="utf-8")[:12]
            rel = f"收藏视频/收藏/{vid}.txt"
            if head.startswith("【没转】"):
                r["口播全文"] = f"非普通话（{rel}）"
            elif head.startswith("【转写质量差"):
                r["口播全文"] = f"质量差（{rel}）"
            else:
                r["口播全文"] = f"有（{rel}）"
            changed = True
            mp4 = t.with_suffix(".mp4")
            if not a.留视频 and mp4.exists():
                mp4.unlink()
        if changed:
            save_lib(lib)
            say("口播结果已写回收藏库")
    say("完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
