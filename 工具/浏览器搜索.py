"""用本机 Chrome 打开抖音网页版，像真人一样搜索并记录结果。

用法：
  venv\\Scripts\\python.exe 浏览器搜索.py login                 # 第一次：打开抖音，扫码登录（建议用小号）
  venv\\Scripts\\python.exe 浏览器搜索.py search 养羊 牛饲料 --pages 3

规矩：
- 用单独的 Chrome 用户目录（工具/chrome-profile），不碰平时的浏览器
- 只读网页自己加载的数据，不伪造签名、不直接调接口
- 翻页之间随机停 3–7 秒；一次少搜几个词
- 弹出滑块验证就停下，等人手动拖完
"""
import argparse
import csv
import json
import random
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
PROFILE = HERE / "chrome-profile"
OUT_DIR = HERE.parent / "中间产物" / "搜索结果"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
SEARCH_API_KEYS = ("/aweme/v1/web/search/item/", "/aweme/v1/web/general/search/")


def open_ctx(p):
    return p.chromium.launch_persistent_context(
        str(PROFILE), executable_path=CHROME, headless=False,
        viewport={"width": 1280, "height": 860}, locale="zh-CN",
        args=["--disable-blink-features=AutomationControlled"])


def logged_in(ctx):
    return any(c["name"] in ("sessionid", "sessionid_ss") and c["value"]
               for c in ctx.cookies("https://www.douyin.com"))


def captcha_on(page):
    try:
        return page.locator("#captcha_container, .captcha_verify_container, iframe[src*='verify']").count() > 0
    except Exception:
        return False


def wait_captcha(page):
    if not captcha_on(page):
        return True
    print("出现验证码，请在弹出的浏览器里手动完成（最多等 2 分钟）", flush=True)
    for _ in range(60):
        time.sleep(2)
        if not captcha_on(page):
            print("验证已通过，继续", flush=True)
            return True
    print("验证没完成，停止本次搜索", flush=True)
    return False


def cmd_login():
    with sync_playwright() as p:
        ctx = open_ctx(p)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.douyin.com/", wait_until="domcontentloaded")
        if logged_in(ctx):
            print("已经是登录状态", flush=True)
        else:
            print("请在弹出的 Chrome 里点「登录」，用抖音 App 扫码（最多等 5 分钟）", flush=True)
            for _ in range(150):
                time.sleep(2)
                if logged_in(ctx):
                    break
            print("登录成功" if logged_in(ctx) else "5 分钟内没检测到登录", flush=True)
        time.sleep(3)
        ctx.close()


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


def row_of(a, kw, rank):
    s = a.get("statistics") or {}
    au = a.get("author") or {}
    digg = s.get("digg_count") or 0
    collect = s.get("collect_count") or 0
    share = s.get("share_count") or 0
    ct = a.get("create_time")
    dur = (a.get("video") or {}).get("duration") or a.get("duration") or 0
    return {
        "关键词": kw, "顺序": rank, "作品ID": a.get("aweme_id"),
        "作者": au.get("nickname", ""), "粉丝": au.get("follower_count", ""),
        "标题": (a.get("desc") or "").replace("\n", " "),
        "发布": datetime.fromtimestamp(ct).strftime("%Y-%m-%d") if ct else "",
        "时长秒": round(dur / 1000) if dur and dur > 1000 else dur,
        "赞": digg, "评": s.get("comment_count", 0), "藏": collect, "转": share,
        "藏赞比": round(collect / digg, 2) if digg else "",
        "转赞比": round(share / digg, 2) if digg else "",
        "链接": f"https://www.douyin.com/video/{a.get('aweme_id')}",
    }


def cmd_search(keywords, pages):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    with sync_playwright() as p:
        ctx = open_ctx(p)
        if not logged_in(ctx):
            print("还没登录，请先运行：浏览器搜索.py login", flush=True)
            ctx.close()
            return 1
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        for kw in keywords:
            got, seen = [], set()

            def on_resp(r):
                if any(k in r.url for k in SEARCH_API_KEYS):
                    try:
                        items = []
                        find_awemes(r.json(), items)
                        for a in items:
                            if a["aweme_id"] not in seen:
                                seen.add(a["aweme_id"])
                                got.append(a)
                    except Exception:
                        pass

            page.on("response", on_resp)
            page.goto(f"https://www.douyin.com/search/{quote(kw)}?type=video", wait_until="domcontentloaded")
            time.sleep(random.uniform(5, 8))
            ok = wait_captcha(page)
            for i in range(pages - 1):
                if not ok:
                    break
                page.mouse.wheel(0, random.randint(2200, 3200))
                time.sleep(random.uniform(3, 7))
                ok = wait_captcha(page)
            page.remove_listener("response", on_resp)

            rows = [row_of(a, kw, i + 1) for i, a in enumerate(got)]
            out = OUT_DIR / f"{stamp}_{kw}.csv"
            if rows:
                with out.open("w", encoding="utf-8-sig", newline="") as f:
                    w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                    w.writeheader()
                    w.writerows(rows)
                print(f"「{kw}」拿到 {len(rows)} 条 → {out}", flush=True)
            else:
                print(f"「{kw}」没拿到结果（可能要验证或页面改版）", flush=True)
            if not ok:
                break
            time.sleep(random.uniform(6, 12))
        ctx.close()
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login")
    s = sub.add_parser("search")
    s.add_argument("keywords", nargs="+")
    s.add_argument("--pages", type=int, default=3)
    a = ap.parse_args()
    if a.cmd == "login":
        cmd_login()
        return 0
    return cmd_search(a.keywords, max(1, min(a.pages, 5)))


if __name__ == "__main__":
    sys.exit(main())
