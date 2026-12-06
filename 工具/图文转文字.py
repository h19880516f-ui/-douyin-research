"""把抖音图文作品的图片用本机 OCR 读成文字。

用法（在 工具/ 目录下）：
  venv\\Scripts\\python.exe 图文转文字.py 文件夹
文件夹里每个子文件夹是一条图文作品（里面是 01.jpg、02.jpg…），
在子文件夹旁边生成同名 .txt；默认读完删图片，加 --留图 保留。
"""
import argparse
import shutil
import sys
from pathlib import Path

from rapidocr_onnxruntime import RapidOCR

IMG = {".jpg", ".jpeg", ".png", ".webp"}


def read_img(ocr, f):
    res, _ = ocr(str(f))
    if not res:
        return ""
    # res: [[box, text, score], ...]；按从上到下、从左到右排，丢掉低置信度
    items = [(b[0][1], b[0][0], t) for b, t, s in res if float(s) >= 0.6 and t.strip()]
    items.sort(key=lambda x: (round(x[0] / 20), x[1]))
    return "\n".join(t for _, _, t in items)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("folder")
    ap.add_argument("--留图", action="store_true")
    a = ap.parse_args()
    root = Path(a.folder)
    ocr = RapidOCR()
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        out = d.with_suffix(".txt")
        if out.exists():
            continue
        imgs = sorted(p for p in d.iterdir() if p.suffix.lower() in IMG)
        if not imgs:
            continue
        parts = []
        for i, f in enumerate(imgs, 1):
            try:
                t = read_img(ocr, f)
            except Exception as e:
                t = f"（读图失败：{str(e)[:40]}）"
            parts.append(f"【图{i}】\n{t or '（没有文字）'}")
        out.write_text("\n\n".join(parts) + "\n", encoding="utf-8")
        print(f"完成：{d.name}　{len(imgs)} 张图 → {out}", flush=True)
        if not a.留图:
            shutil.rmtree(d, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
