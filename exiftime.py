#!/usr/bin/env python3
"""按文件 mtime 恢复图片时间顺序，复制到新目录并按时间戳重命名。

背景：目标图片不含 EXIF，只能以文件修改时间（mtime）作为时间来源。
规则：
  - 新文件名格式：YYYYMMDD_HHMMSS_<序号>.<扩展名>
  - 同一秒内有多张图时，按原始文件名排序后从 001 起编号
  - 复制使用 shutil.copy2，保留原始 mtime
  - 同时在输出目录生成 rename_map.csv 映射清单（原文件名 -> 新文件名 -> 时间来源）
  - 原目录不做任何修改
"""

import argparse
import csv
import math
import os
import shutil
import sys
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff", ".heic", ".heif"}
MANIFEST_NAME = "rename_map.csv"


def collect_images(input_dir: str, recursive: bool) -> list[str]:
    """收集目录下的图片文件名（仅文件名，按原文件名排序）。"""
    if recursive:
        names = []
        for root, _, files in os.walk(input_dir):
            for f in files:
                if os.path.splitext(f)[1].lower() in IMAGE_EXTS:
                    rel = os.path.relpath(os.path.join(root, f), input_dir)
                    names.append(rel)
        return sorted(names)
    names = []
    for f in os.listdir(input_dir):
        p = os.path.join(input_dir, f)
        if os.path.isfile(p) and os.path.splitext(f)[1].lower() in IMAGE_EXTS:
            names.append(f)
    return sorted(names)


def format_ts(ts: float, tz: ZoneInfo | None) -> datetime:
    """把 mtime 时间戳转成本地（或指定时区）datetime，精确到秒。"""
    sec = math.floor(ts)
    if tz is not None:
        return datetime.fromtimestamp(sec, tz)
    return datetime.fromtimestamp(sec)


def build_plan(input_dir: str, names: list[str], tz: ZoneInfo | None):
    """按 (mtime秒, 原文件名) 排序并生成每张图的新文件名。"""
    entries = []
    for name in names:
        st = os.stat(os.path.join(input_dir, name))
        ts_sec = math.floor(st.st_mtime)
        entries.append((ts_sec, name, st.st_mtime))
    entries.sort(key=lambda x: (x[0], x[1]))

    by_second = defaultdict(list)
    for ts_sec, name, _ in entries:
        by_second[ts_sec].append(name)

    plan = []
    for ts_sec in sorted(by_second):
        group = by_second[ts_sec]  # 已按原文件名排序
        width = max(3, len(str(len(group))))
        dt = format_ts(ts_sec, tz)
        for seq, name in enumerate(group, start=1):
            stem, ext = os.path.splitext(name)
            ext = ext.lower()
            if not ext:
                ext = ".jpg"
            new_name = f"{dt.strftime('%Y%m%d_%H%M%S')}_{seq:0{width}d}{ext}"
            plan.append(
                {
                    "original_name": name,
                    "new_name": new_name,
                    "mtime": dt.isoformat(sep=" "),
                    "mtime_ts": ts_sec,
                    "seq_in_second": seq,
                    "time_source": "mtime",
                }
            )
    return plan


def write_manifest(manifest_path: str, plan: list[dict]) -> None:
    fields = [
        "original_name",
        "new_name",
        "mtime",
        "mtime_ts",
        "seq_in_second",
        "time_source",
    ]
    with open(manifest_path, "w", newline="", encoding="utf-8-sig") as fp:
        writer = csv.DictWriter(fp, fieldnames=fields)
        writer.writeheader()
        writer.writerows(plan)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="按 mtime 恢复图片时间顺序，复制到新目录并按时间戳重命名（不修改原目录）。"
    )
    parser.add_argument("input_dir", help="原始图片目录")
    parser.add_argument(
        "-o",
        "--output-dir",
        default=None,
        help="输出目录（默认为 <input_dir>_mtime_ordered）",
    )
    parser.add_argument(
        "--recursive", action="store_true", help="递归处理子目录中的图片"
    )
    parser.add_argument(
        "--tz",
        default=None,
        help="命名使用的时区，如 Asia/Shanghai；默认使用系统本地时区",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="只计算并打印方案，不复制、不写清单"
    )
    parser.add_argument(
        "--overwrite", action="store_true", help="输出目录已存在同名文件时覆盖"
    )
    args = parser.parse_args()

    input_dir = os.path.abspath(args.input_dir)
    if not os.path.isdir(input_dir):
        print(f"错误：输入目录不存在：{input_dir}", file=sys.stderr)
        return 1

    output_dir = args.output_dir or (input_dir.rstrip(os.sep) + "_mtime_ordered")
    output_dir = os.path.abspath(output_dir)
    if output_dir == input_dir:
        print("错误：输出目录不能与输入目录相同。", file=sys.stderr)
        return 1

    tz = ZoneInfo(args.tz) if args.tz else None

    names = collect_images(input_dir, args.recursive)
    if not names:
        print(f"未在 {input_dir} 中找到图片。")
        return 0

    plan = build_plan(input_dir, names, tz)

    total = len(plan)
    sec_groups = len({p["mtime_ts"] for p in plan})
    first_dt = min(p["mtime"] for p in plan)
    last_dt = max(p["mtime"] for p in plan)
    print(f"图片总数：{total}")
    print(f"时间跨度（mtime）：{first_dt}  ~  {last_dt}（{sec_groups} 个不同秒）")
    print("示例映射（前 5 条）：")
    for p in plan[:5]:
        print(f"  {p['original_name']}  ->  {p['new_name']}")

    if args.dry_run:
        print("dry-run：未复制任何文件，未写清单。")
        return 0

    os.makedirs(output_dir, exist_ok=True)
    copied = 0
    skipped = 0
    for p in plan:
        src = os.path.join(input_dir, p["original_name"])
        dst = os.path.join(output_dir, p["new_name"])
        if os.path.exists(dst) and not args.overwrite:
            skipped += 1
            continue
        dst_parent = os.path.dirname(dst)
        if dst_parent:
            os.makedirs(dst_parent, exist_ok=True)
        shutil.copy2(src, dst)  # 保留 mtime
        copied += 1

    manifest_path = os.path.join(output_dir, MANIFEST_NAME)
    write_manifest(manifest_path, plan)

    print(f"已复制：{copied} 张，跳过已存在：{skipped} 张")
    print(f"输出目录：{output_dir}")
    print(f"映射清单：{manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
