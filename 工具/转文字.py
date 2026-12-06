"""把本地视频/音频转成口播全文（简体中文）。

用法：
  venv\\Scripts\\python.exe 转文字.py <视频文件或文件夹> [--out 输出文件夹] [--model medium|small]（默认 medium）

- 每个视频出一个同名 .txt，已经转过的跳过
- 模型放在本目录 models/faster-whisper-<名字>/，从 ModelScope 下载（HuggingFace 国内下不动）
"""
import argparse
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent

from faster_whisper import WhisperModel  # noqa: E402
import opencc  # noqa: E402

EXTS = {".mp4", ".mov", ".m4a", ".mp3", ".wav", ".aac", ".flv", ".mkv", ".webm"}
PROMPT = "以下是普通话的口播内容，使用简体中文和标点符号。"
# 行业术语，提高识别率；在 术语.txt 里加词，空格或换行分隔
_terms = HERE / "术语.txt"
HOTWORDS = " ".join(_terms.read_text(encoding="utf-8").split()) if _terms.exists() else None


def fix_punct(s: str) -> str:
    for a, b in ((",", "，"), ("?", "？"), ("!", "！"), (":", "："), (";", "；")):
        s = s.replace(a, b)
    # 模型常用空格代替逗号：两个汉字之间的空格换成「，」
    s = re.sub(r"(?<=[一-鿿])\s+(?=[一-鿿])", "，", s.strip())
    if s and s[-1] not in "，。？！：；…":
        s += "。"
    return s


def collect(target: Path):
    if target.is_file():
        return [target]
    return sorted(p for p in target.rglob("*") if p.suffix.lower() in EXTS)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("target")
    ap.add_argument("--out", default=None, help="输出文件夹，默认和视频放一起")
    ap.add_argument("--model", default="medium", help="medium 更准（约视频时长的 1.5–3 倍）；small 快一半")
    a = ap.parse_args()

    files = collect(Path(a.target))
    if not files:
        print("没找到视频或音频文件")
        return 1
    local = HERE / "models" / f"faster-whisper-{a.model}"
    if not (local / "model.bin").exists():
        print(f"本地没有模型 {local}，请先从 modelscope.cn/models/Systran/faster-whisper-{a.model} 下载")
        return 1
    model = WhisperModel(str(local), device="cpu", compute_type="int8", cpu_threads=6)
    t2s = opencc.OpenCC("t2s")
    for f in files:
        out_dir = Path(a.out) if a.out else f.parent
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / (f.stem + ".txt")
        if out.exists():
            print(f"跳过（已转过）：{f.name}")
            continue
        t0 = time.time()
        # 先认语言：不是普通话（纯音乐、方言歌、外语）就不转，免得模型胡编
        # 取最多 4 段（每段 30 秒）一起判断，避免开头是音乐、后面才说话时误判
        _, det = model.transcribe(str(f), language=None, vad_filter=True,
                                  language_detection_segments=4, language_detection_threshold=0.5)
        if det.language != "zh" or det.language_probability < 0.5:
            out.write_text(f"【没转】检测到的语言是 {det.language}（把握 {det.language_probability:.0%}），"
                           f"可能是纯音乐、方言或外语\n", encoding="utf-8")
            print(f"跳过（不是普通话：{det.language} {det.language_probability:.0%}）：{f.name}")
            continue
        segs, info = model.transcribe(str(f), language="zh", initial_prompt=PROMPT,
                                      hotwords=HOTWORDS, vad_filter=True, beam_size=5,
                                      condition_on_previous_text=False)
        lines = [fix_punct(t2s.convert(s.text.strip())) for s in segs if s.text.strip()]
        # 质量检查：重复行太多，或汉字太少，标出来
        if lines:
            dup = 1 - len(set(lines)) / len(lines)
            cjk = sum(1 for ch in "".join(lines) if "一" <= ch <= "鿿") / max(1, len("".join(lines)))
            if dup > 0.3 or cjk < 0.6:
                lines.insert(0, f"【转写质量差，仅供参考】重复 {dup:.0%}，汉字占比 {cjk:.0%}")
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"完成：{f.name}　时长 {info.duration:.0f} 秒，用时 {time.time()-t0:.0f} 秒 → {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
