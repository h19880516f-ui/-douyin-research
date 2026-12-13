"""场景调研（2026-12-12）：学星盒「营销大数据」的购买场景 + 四分类，用本机能拿到的数代替搜索热度。

用法（在 工具/ 目录下）：
  venv\\Scripts\\python.exe 场景调研.py 场景表.csv --同行 同行表.csv [--输出 目录] [--翻页 15] [--评论 3] [--时间 7|180]
  只改场景表 / 阈值重算（不再搜）：加 --复用 上次输出/搜索原始 --复用评论 中间产物/评论区/日期_时间

场景表.csv 列（模板见 中间产物/场景表模板_v2.csv）：
  场景, 谁在什么情况下, 生意类型(大众消费品/商品/招商/招生；只有大众消费品用 7 天), 常见阶段(Demand种草/Discover发现/Acquaint了解(理性)/Acquaint了解(感性)/Buy购买/Consider观望，和内容工厂同一套标签), 搜索词1, 搜索词2, 搜索词3, 必含词, 排除词
  必含词选填：「+」连接的每组都要有，组里用 / 隔开的有一个就行（例：牛+咳/喘），不满足的不计数；排除词选填，标题含任一个就不计数（例：猫/火锅/羊肉）（12-12 试跑：抖音会混进人民日报、人的肠胃病等沾边内容）
同行表.csv 列：类型(账号/品牌词), 名称

每个场景的每个搜索词：综合排序 + 时间窗口（默认 180 天；生意类型填「大众消费品」的才用 7 天）搜一次，翻 --翻页 屏，不去广告（算份额要算上带推广的）。
然后算：
  结果数      场景内去重后的条数（翻到上限还有新的记「≥」）
  爆款数      互动（赞+评+藏+转）≥ 本次全部结果互动中位数 × 3
  机会指数    结果数百分位 × 50 + 爆款数百分位 × 50（0–100，代替值，不是抖音真实搜索热度）
  同行份额    作者在同行账号里、或标题含同行品牌词的条数 ÷ 结果数
  同行互动比  同行内容互动中位数 ÷ 本次全部结果互动中位数
  评论疑问数 / 咨询评论数   每个场景互动最高的 --评论 条视频，用 浏览器评论.py 读一级评论后数
四分类：
  同行份额 ≥35%                                   → 竞争激烈
  机会指数 ≥ 各场景中位数 且 同行份额 ≤15%        → 内容空白
  同行份额 15%–35% 且 同行互动比 <0.7                → 竞品弱势
  同行份额 15%–35% 且 只有评论疑问 ≥10                → 竞品弱势（待核对）：Claude 读评论原话后再定
  其余                                            → 常规
阈值是从星盒示例反推的默认值，可用参数改。评论疑问是脚本按问句数的，「同行没讲清」要 Claude 读评论核对。
"""
import argparse
import csv
import statistics
import subprocess
import sys
import time
import random
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import importlib.util

HERE = Path(__file__).resolve().parent
PROJ = HERE.parent
PY = HERE / "venv" / "Scripts" / "python.exe"

spec = importlib.util.spec_from_file_location("bs4_search", HERE / "浏览器搜索_v4.py")
bs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bs)

WINDOW = {"大众消费品": "7"}  # 其余（商品、招商、招生、小众行业）都是 180 天（12-12 用户定）
ASK = ("？", "?", "吗", "怎么", "会不会", "能不能", "是不是", "有没有", "多少", "哪", "咋")
INTENT = {
    "通用": ("多少钱", "价格", "价钱", "怎么买", "哪里买", "哪买", "链接", "联系", "私信", "电话", "微信", "地址", "在哪", "怎么联系"),
    "商品": ("有货", "发货", "包邮", "下单"),
    "招商": ("加盟", "代理", "合作", "投资", "门槛", "保证金", "怎么做", "能做吗", "拿货", "进货"),
    "招生": ("报名", "怎么报", "学费", "招生", "报考", "拿证", "几年", "能报吗", "名额"),
}


def say(*a):
    print(*a, flush=True)


def read_csv(p):
    with open(p, encoding="utf-8-sig", newline="") as f:
        return [{k.strip(): (v or "").strip() for k, v in r.items() if k} for r in csv.DictReader(f)]


def inter(r):
    return sum(int(r.get(k) or 0) for k in ("赞", "评", "藏", "转"))


def pct_ranks(vals):
    n = len(vals)
    if n == 1:
        return [50.0]
    order = sorted(vals)
    out = []
    for v in vals:
        lo = order.index(v)
        hi = n - 1 - order[::-1].index(v)
        out.append((lo + hi) / 2 / (n - 1) * 100)
    return out


def median(xs):
    return statistics.median(xs) if xs else 0


def is_peer(r, accounts, brands):
    au = r.get("作者", "")
    if any(a and (a in au or (au and au in a)) for a in accounts):
        return True
    return any(b and b in r.get("标题", "") for b in brands)


def safe_search(a):
    """单个词出错（如 Page.goto 超时）不让整批停下，当作没拿到。"""
    try:
        return bs.video_one(a, []) or []
    except Exception as e:
        say(f"  「{a.keyword}」出错：{str(e).splitlines()[0][:80]}")
        return []


def load_saved(d, word, window):
    """--复用：从上次的 搜索原始/ 里读这个词最新的 csv，不再开浏览器。"""
    fs = sorted(d.glob(f"*_{word}_排序综合_时间{window}_*.csv"))
    if not fs:
        say(f"  「{word}」在 {d} 里没有存过的结果")
        return [], False
    rows = read_csv(fs[-1])
    return rows, len(rows) >= 150


def search_scene(sc, args, out_dir):
    window = args.时间 or WINDOW.get(sc["生意类型"], "180")
    words = [sc.get(k) for k in ("搜索词1", "搜索词2", "搜索词3") if sc.get(k)]
    rows, seen, capped = [], set(), False
    for i, w in enumerate(words):
        a = SimpleNamespace(keyword=w, 排序="综合", 时间=window, 时长="不限", 条数=150, 去广告=False,
                            转文字=0, 留视频=False, 形式="不限", 翻页=args.翻页, 到顶=False)
        if args.复用:
            got, a.到顶 = load_saved(Path(args.复用), w, window)
        else:
            got = safe_search(a)
            if got == []:  # 筛选项点不到、页面打开超时等偶发情况，停一会儿重试一次
                say(f"  「{w}」没拿到，20 秒后重试一次")
                time.sleep(20)
                got = safe_search(a)
        if got == 1:  # 没登录
            sys.exit("抖音网页没登录：先运行 浏览器搜索_v4.py login")
        capped = capped or a.到顶
        # 必含词：「+」连接的每一组都要有，组里「/」隔开的有一个就行。例：牛+咳/喘
        groups = [[x.strip() for x in g.replace("、", "/").split("/") if x.strip()]
                  for g in (sc.get("必含词") or "").split("+")]
        groups = [g for g in groups if g]
        bad = [x.strip() for x in (sc.get("排除词") or "").replace("、", "/").split("/") if x.strip()]
        if groups or bad:
            keep = [r for r in got if all(any(m in r["标题"] for m in g) for g in groups)
                    and not any(b in r["标题"] for b in bad)]
            sc.setdefault("_不相关", 0)
            sc["_不相关"] += len(got) - len(keep)
            got = keep
        for r in got:
            if r["作品ID"] not in seen:
                seen.add(r["作品ID"])
                r["场景"] = sc["场景"]
                rows.append(r)
        say(f"  「{w}」近 {window} 天 {len(got)} 条" + ("（翻到上限还有）" if a.到顶 else ""))
        if i < len(words) - 1:
            time.sleep(random.uniform(8, 15))
    return rows, capped, window


def read_comments(ids, n_limit):
    root = PROJ / "中间产物" / "评论区"
    before = set(p.name for p in root.iterdir()) if root.exists() else set()
    subprocess.run([str(PY), str(HERE / "浏览器评论.py"), *ids, "--上限", str(n_limit), "--展开", "0"], check=False)
    new = sorted(set(p.name for p in root.iterdir()) - before)
    if not new:
        return {}, None
    d = root / new[-1]
    out = {}
    for vid in ids:
        f = d / f"{vid}.csv"
        if f.exists():
            out[vid] = [r for r in read_csv(f) if r.get("层级") == "一级"]
    return out, d


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("场景表")
    ap.add_argument("--同行", help="同行表.csv：类型(账号/品牌词), 名称")
    ap.add_argument("--输出", help="默认 中间产物/场景调研/日期_时间/")
    ap.add_argument("--翻页", type=int, default=15)
    ap.add_argument("--评论", type=int, default=3, help="每个场景读几条视频的评论，0＝不读")
    ap.add_argument("--评论上限", type=int, default=100)
    ap.add_argument("--时间", choices=["1", "7", "180"], help="不填就按生意类型：大众消费品 7，其余 180")
    ap.add_argument("--爆款倍数", type=float, default=3.0)
    ap.add_argument("--空白线", type=float, default=0.15)
    ap.add_argument("--激烈线", type=float, default=0.35)
    ap.add_argument("--最少条数", type=int, default=20, help="结果少于这个数的场景，依据里标「样本少」")
    ap.add_argument("--复用", help="上次输出里的 搜索原始/ 目录：直接用存过的结果重算，不再搜")
    ap.add_argument("--复用评论", help="上次的评论区目录（中间产物/评论区/日期_时间）：读过的不再读，只补没读过的")
    a = ap.parse_args()

    scenes = [s for s in read_csv(a.场景表) if s.get("场景")]
    accounts, brands = [], []
    if a.同行:
        for r in read_csv(a.同行):
            (brands if r.get("类型") == "品牌词" else accounts).append(r.get("名称", ""))
    out_dir = Path(a.输出) if a.输出 else PROJ / "中间产物" / "场景调研" / datetime.now().strftime("%Y-%m-%d_%H%M")
    out_dir.mkdir(parents=True, exist_ok=True)
    bs.OUT_DIR = out_dir / "搜索原始"
    say(f"{len(scenes)} 个场景，同行账号 {len(accounts)} 个、品牌词 {len(brands)} 个 → {out_dir}")

    allrows, info = [], []
    for k, sc in enumerate(scenes, 1):
        say(f"[{k}/{len(scenes)}] {sc['场景']}")
        rows, capped, window = search_scene(sc, a, out_dir)
        allrows += rows
        info.append({"sc": sc, "rows": rows, "capped": capped, "window": window})
        if k < len(scenes) and not a.复用:
            time.sleep(random.uniform(10, 20))

    all_med = median([inter(r) for r in allrows])
    hit_line = all_med * a.爆款倍数
    for it in info:
        rs = it["rows"]
        peers = [r for r in rs if is_peer(r, accounts, brands)]
        it.update(结果数=len(rs), 爆款数=sum(1 for r in rs if inter(r) >= hit_line and hit_line > 0),
                  同行条数=len(peers), 同行份额=len(peers) / len(rs) if rs else 0,
                  同行互动比=(median([inter(r) for r in peers]) / all_med) if peers and all_med else None,
                  top=sorted(rs, key=inter, reverse=True)[: a.评论])
    for it, s1, s2 in zip(info, pct_ranks([i["结果数"] for i in info]), pct_ranks([i["爆款数"] for i in info])):
        it["机会指数"] = round(s1 * 0.5 + s2 * 0.5, 1)

    # 评论：一次开浏览器读完
    cdir = None
    if a.评论:
        ids = [r["作品ID"] for it in info for r in it["top"] if int(r.get("评") or 0) > 0]
        say(f"读评论：{len(ids)} 条视频")
        cm = {}
        if a.复用评论:
            cdir = Path(a.复用评论)
            for vid in ids:
                fp = cdir / f"{vid}.csv"
                if fp.exists():
                    cm[vid] = [r for r in read_csv(fp) if r.get("层级") == "一级"]
        todo = [v for v in ids if v not in cm]
        if todo:
            say(f"  其中 {len(todo)} 条没读过，开浏览器读")
            more, d2 = read_comments(todo, a.评论上限)
            cm.update(more)
            cdir = f"{cdir}；{d2}" if cdir else d2
        for it in info:
            kinds = INTENT["通用"] + INTENT.get(it["sc"]["生意类型"], ())
            cs = [c for r in it["top"] for c in cm.get(r["作品ID"], [])]
            it["评论读了"] = len(cs)
            it["评论疑问数"] = sum(1 for c in cs if any(w in c["原话"] for w in ASK))
            it["咨询评论数"] = sum(1 for c in cs if any(w in c["原话"] for w in kinds))
            it["咨询例句"] = [c["原话"][:40] for c in cs if any(w in c["原话"] for w in kinds)][:3]

    opp_med = median([i["机会指数"] for i in info])
    for it in info:
        sh, ratio, ask = it["同行份额"], it["同行互动比"], it.get("评论疑问数", 0)
        why = []
        if sh >= a.激烈线:
            cls = "竞争激烈"
            why.append(f"同行份额 {sh:.0%} ≥ {a.激烈线:.0%}")
        elif it["机会指数"] >= opp_med and sh <= a.空白线:
            cls = "内容空白"
            why.append(f"机会指数 {it['机会指数']} ≥ 中位数 {opp_med}，同行份额 {sh:.0%} ≤ {a.空白线:.0%}")
        elif sh > a.空白线 and ((ratio is not None and ratio < 0.7) or ask >= 10):
            weak = ratio is not None and ratio < 0.7
            cls = "竞品弱势" if weak else "竞品弱势（待核对）"
            if weak:
                why.append(f"同行互动只有全部的 {ratio:.0%}")
            if ask >= 10:
                why.append(f"评论疑问 {ask} 条" + ("" if weak else "，只靠这一条触发：Claude 读评论原话，确认是养殖户真问题、同行没讲清才算竞品弱势，否则改常规"))
            if it["sc"]["生意类型"] == "招生":
                why.append("招生类：同行互动低可能是广告法第 24 条不能讲效果，不一定是没做好")
        else:
            cls = "常规"
            why.append("机会指数低于中位数" if it["机会指数"] < opp_med else "不满足上面三类")
        if it["结果数"] < a.最少条数:
            why.append(f"样本少（{it['结果数']} 条 < {a.最少条数}），只作参考")
        if it["sc"].get("_不相关"):
            why.append(f"标题不含必含词去掉 {it['sc']['_不相关']} 条")
        it["分类"], it["依据"] = cls, "；".join(why)

    order = {"内容空白": 0, "竞品弱势": 1, "竞品弱势（待核对）": 2, "竞争激烈": 3, "常规": 4}
    info.sort(key=lambda i: (order[i["分类"]], -i["机会指数"]))

    cols = ["场景", "谁在什么情况下", "生意类型", "常见阶段", "窗口天数", "结果数", "爆款数", "机会指数",
            "同行条数", "同行份额", "同行互动比", "评论读了", "评论疑问数", "咨询评论数", "分类", "依据", "互动最高的一条"]
    table = []
    for it in info:
        sc = it["sc"]
        top = it["top"][0] if it["top"] else None
        table.append({
            "场景": sc["场景"], "谁在什么情况下": sc.get("谁在什么情况下", ""), "生意类型": sc["生意类型"],
            "常见阶段": sc.get("常见阶段", ""), "窗口天数": it["window"],
            "结果数": ("≥" if it["capped"] else "") + str(it["结果数"]), "爆款数": it["爆款数"], "机会指数": it["机会指数"],
            "同行条数": it["同行条数"], "同行份额": f"{it['同行份额']:.0%}",
            "同行互动比": "" if it["同行互动比"] is None else f"{it['同行互动比']:.2f}",
            "评论读了": it.get("评论读了", ""), "评论疑问数": it.get("评论疑问数", ""), "咨询评论数": it.get("咨询评论数", ""),
            "分类": it["分类"], "依据": it["依据"],
            "互动最高的一条": f"{top['标题'][:30]} {top['链接']}" if top else "",
        })
    with open(out_dir / "场景调研结果.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(table)
    with open(out_dir / "全部结果.csv", "w", encoding="utf-8-sig", newline="") as f:
        c2 = ["场景", "关键词", "作品ID", "作者", "作者粉丝", "标题", "发布", "时长秒", "赞", "评", "藏", "转", "标记", "链接"]
        w = csv.DictWriter(f, fieldnames=c2 + ["互动", "同行", "爆款"], extrasaction="ignore")
        w.writeheader()
        for r in allrows:
            w.writerow({**r, "互动": inter(r), "同行": "是" if is_peer(r, accounts, brands) else "",
                        "爆款": "是" if hit_line and inter(r) >= hit_line else ""})

    md = ["# 场景调研结果（草稿）", "",
          f"- 抓取：{datetime.now():%Y-%m-%d %H:%M}，抖音网页版浏览器代搜；综合排序，每个词翻 {a.翻页} 屏，不去广告",
          f"- 全部结果 {len(allrows)} 条，互动中位数 {all_med:g}，爆款线 {hit_line:g}（中位数 × {a.爆款倍数:g}）",
          "- **机会指数是代替值**：结果数和爆款数在各场景里的排名各占 50 分，不是抖音真实搜索热度；结果数带「≥」的是翻到上限还有",
          f"- 分类线：同行份额 ≤{a.空白线:.0%} 且机会指数 ≥ 中位数 {opp_med} 为内容空白；≥{a.激烈线:.0%} 为竞争激烈；"
          "中间且同行互动比 <0.7 为竞品弱势；只有评论疑问 ≥10 的标「竞品弱势（待核对）」",
          f"- 同行：账号 {('、'.join(accounts) or '无')}；品牌词 {('、'.join(brands) or '无')}",
          (f"- 评论原话：{cdir}" if cdir else "- 没读评论"), "",
          "| 场景 | 类型 | 阶段 | 天 | 结果数 | 爆款 | 机会指数 | 同行份额 | 同行互动比 | 疑问/咨询 | 分类 | 依据 |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for t in table:
        md.append(f"| {t['场景']} | {t['生意类型']} | {t['常见阶段']} | {t['窗口天数']} | {t['结果数']} | {t['爆款数']} | "
                  f"{t['机会指数']} | {t['同行份额']} | {t['同行互动比'] or '—'} | {t['评论疑问数']}/{t['咨询评论数']} | "
                  f"**{t['分类']}** | {t['依据']} |")
    md += ["", "## 每个场景互动最高的几条", ""]
    for it in info:
        md.append(f"### {it['sc']['场景']}（{it['分类']}）")
        for r in it["top"]:
            md.append(f"- [{r['标题'][:40]}]({r['链接']}) · {r['作者']} · 互动 {inter(r)}" + (" · 同行" if is_peer(r, accounts, brands) else ""))
        if it.get("咨询例句"):
            md.append("- 咨询类评论：" + " / ".join(f"「{x}」" for x in it["咨询例句"]))
        md.append("")
    (out_dir / "场景调研结果.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    say(f"完成 → {out_dir / '场景调研结果.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
