#!/usr/bin/env python3
"""恢复无 EXIF 双目图片的时间顺序、左右对应关系并复制输出。

输入图片不含 EXIF，因此时间来源只能是文件 mtime。
配对策略：
  1. 只在 mtime 接近的图片中建立候选；
  2. 用缩略图余弦相似度筛选候选；
  3. 用低分辨率块匹配检查双目视差几何；
  4. 用最大权一对一匹配，避免一图多配；
  5. 低置信或无法配对的图片复制到 unmatched/，不强行配对。

输出结构：
  output_dir/
    left/YYYYMMDD_HHMMSS_NNNN_L.JPG
    right/YYYYMMDD_HHMMSS_NNNN_R.JPG
    unmatched/UNMATCHED_<原文件名>
    stereo_pairs.csv
    unmatched.csv
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import shutil
import sys
import tempfile
from collections import defaultdict
from datetime import datetime
from multiprocessing import Pool
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from PIL import Image

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}

# 低分辨率灰度图。640x544 -> 160x136，足以做候选匹配和视差趋势判断。
GRAY_W = 160
GRAY_H = 136
DESC_W = 16
DESC_H = 16
PATCH = 10
SEARCH_X = 40
SEARCH_Y = 3
BAND_YS = tuple(range(24, GRAY_H - PATCH - 2, 10))
BAND_XS = tuple(range(SEARCH_X, GRAY_W - SEARCH_X - PATCH + 1, 20))

# worker 进程使用的全局只读内存映射。
_WORK_GRAY: np.memmap | None = None
_WORK_FILES: np.ndarray | None = None
_WORK_MTIME: np.ndarray | None = None


def collect_images(input_dir: str) -> list[str]:
    """收集输入目录第一层图片，返回按原文件名排序的相对文件名。"""
    names = []
    for entry in os.scandir(input_dir):
        if entry.is_file() and Path(entry.name).suffix.lower() in IMAGE_EXTS:
            names.append(entry.name)
    return sorted(names)


def read_gray(path: str) -> np.ndarray:
    """读取并缩放为 uint8 灰度图。"""
    with Image.open(path) as image:
        image = image.convert("L").resize((GRAY_W, GRAY_H), Image.Resampling.BILINEAR)
        return np.asarray(image, dtype=np.uint8)


def normalized_descriptor(gray: np.ndarray) -> np.ndarray:
    """把低分辨率灰度图变为零均值、单位范数的 16x16 描述子。"""
    image = Image.fromarray(gray).resize(
        (DESC_W, DESC_H), Image.Resampling.BILINEAR
    )
    vector = np.asarray(image, dtype=np.float32).reshape(-1)
    vector -= vector.mean()
    norm = np.linalg.norm(vector)
    return vector / (norm + 1e-6)


def build_cache(input_dir: str, names: list[str], cache_path: str) -> np.ndarray:
    """建立共享灰度缓存，并返回 16x16 描述子矩阵。"""
    gray = np.memmap(
        cache_path,
        dtype=np.uint8,
        mode="w+",
        shape=(len(names), GRAY_H, GRAY_W),
    )
    descriptors = np.empty((len(names), DESC_W * DESC_H), dtype=np.float32)
    for index, name in enumerate(names):
        image = read_gray(os.path.join(input_dir, name))
        gray[index] = image
        descriptors[index] = normalized_descriptor(image)
        if (index + 1) % 1000 == 0 or index + 1 == len(names):
            print(f"已预处理缩略图：{index + 1}/{len(names)}")
    gray.flush()
    return descriptors


def make_candidates(
    descriptors: np.ndarray,
    mtimes: np.ndarray,
    max_delta: float,
    top_k: int,
    min_cosine: float,
) -> dict[tuple[int, int], float]:
    """按时间窗口和缩略图相似度生成无向候选边。"""
    order = np.argsort(mtimes, kind="stable")
    sorted_times = mtimes[order]
    candidates: dict[tuple[int, int], float] = {}

    for position, index in enumerate(order):
        timestamp = mtimes[index]
        begin = int(np.searchsorted(sorted_times, timestamp - max_delta, side="left"))
        end = int(np.searchsorted(sorted_times, timestamp + max_delta, side="right"))
        local = order[begin:end]
        local = local[local != index]
        if local.size == 0:
            continue

        similarity = descriptors[local] @ descriptors[index]
        keep_count = min(top_k, local.size)
        if keep_count < local.size:
            selected = np.argpartition(-similarity, keep_count - 1)[:keep_count]
        else:
            selected = np.arange(local.size)

        for local_index in selected:
            other = int(local[local_index])
            cosine = float(similarity[local_index])
            if cosine < min_cosine:
                continue
            edge = (min(int(index), other), max(int(index), other))
            old = candidates.get(edge)
            if old is None or cosine > old:
                candidates[edge] = cosine

        if (position + 1) % 2000 == 0 or position + 1 == len(order):
            print(f"已生成候选：{position + 1}/{len(order)}")
    return candidates


def stereo_profile(left: np.ndarray, right: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """对一对图片做低分辨率二维搜索，得到每个图像行带的 dx、dy 和匹配质量。"""
    ys: list[int] = []
    dxs: list[int] = []
    dys: list[int] = []
    qualities: list[float] = []

    for y in BAND_YS:
        accumulated = np.full((2 * SEARCH_Y + 1, 2 * SEARCH_X + 1), np.inf)
        used = 0
        for dy_index, dy in enumerate(range(-SEARCH_Y, SEARCH_Y + 1)):
            shifted_y = y + dy
            if shifted_y < 0 or shifted_y + PATCH > GRAY_H:
                continue
            total = np.zeros(2 * SEARCH_X + 1, dtype=np.float64)
            patch_count = 0
            for x in BAND_XS:
                source_patch = left[y : y + PATCH, x : x + PATCH].astype(np.float32)
                variance = float(source_patch.var())
                if variance < 36.0:
                    continue
                search_strip = right[
                    shifted_y : shifted_y + PATCH,
                    x - SEARCH_X : x + SEARCH_X + PATCH,
                ].astype(np.float32)
                windows = np.lib.stride_tricks.sliding_window_view(
                    search_strip, (PATCH, PATCH)
                )[0]
                error = ((windows - source_patch) ** 2).mean(axis=(1, 2))
                total += error / (variance + 1e-6)
                patch_count += 1
            if patch_count >= 2:
                accumulated[dy_index] = total / patch_count
                used = max(used, patch_count)

        if used < 2 or not np.isfinite(accumulated).any():
            ys.append(y)
            dxs.append(0)
            dys.append(0)
            qualities.append(0.0)
            continue

        best = np.unravel_index(np.argmin(accumulated), accumulated.shape)
        best_y, best_x = int(best[0]), int(best[1])
        best_error = float(accumulated[best])
        row = accumulated[best_y].copy()
        row[max(0, best_x - 2) : best_x + 3] = np.inf
        second_error = float(row.min()) if np.isfinite(row).any() else best_error

        ys.append(y)
        dxs.append(best_x - SEARCH_X)
        dys.append(best_y - SEARCH_Y)
        qualities.append(second_error / (best_error + 1e-6))

    return (
        np.asarray(ys, dtype=np.float32),
        np.asarray(dxs, dtype=np.float32),
        np.asarray(dys, dtype=np.float32),
        np.asarray(qualities, dtype=np.float32),
    )


def geometry_score(left: np.ndarray, right: np.ndarray) -> dict[str, float] | None:
    """计算双目几何分数，并返回视差方向信息。"""
    ys, dxs, dys, qualities = stereo_profile(left, right)
    valid = (qualities >= 1.15) & (np.abs(dxs) < SEARCH_X - 2)
    if int(valid.sum()) < 5:
        return None

    fit_y = ys[valid]
    fit_dx = dxs[valid]
    slope, intercept = np.polyfit(fit_y, fit_dx, 1)
    prediction = slope * fit_y + intercept
    residual = fit_dx - prediction
    total = float(((fit_dx - fit_dx.mean()) ** 2).sum()) + 1e-6
    r2 = 1.0 - float((residual**2).sum()) / total
    zero_y = -intercept / slope if abs(slope) > 1e-6 else 9999.0

    bottom = fit_dx[fit_y >= np.percentile(fit_y, 60)]
    if bottom.size == 0:
        return None
    bottom_abs_dx = float(np.median(np.abs(bottom)))
    dy_zero_ratio = float(np.mean(np.abs(dys[valid]) <= 1.0))
    median_abs_dy = float(np.median(np.abs(dys[valid])))
    order = np.argsort(fit_y)
    ordered_dx = fit_dx[order]
    direction = 1.0 if slope >= 0 else -1.0
    monotonic_ratio = float(np.mean(np.diff(ordered_dx) * direction >= -2.0))
    quality = float(np.median(qualities[valid]))

    # 排除“仅仅是同一相机连续帧”的近似水平平移或不稳定匹配。
    if not (0.10 <= abs(float(slope)) <= 0.90):
        return None
    if r2 < 0.68 or monotonic_ratio < 0.62:
        return None
    if median_abs_dy > 1.2 or dy_zero_ratio < 0.60:
        return None
    if bottom_abs_dx < 4.0:
        return None
    if not (-100.0 <= zero_y <= 170.0):
        return None

    r2_score = max(0.0, min(1.0, r2))
    slope_score = max(0.0, 1.0 - abs(abs(float(slope)) - 0.36) / 0.40)
    mono_score = max(0.0, min(1.0, monotonic_ratio))
    dy_score = max(0.0, min(1.0, dy_zero_ratio))
    quality_score = max(0.0, min(1.0, (quality - 1.0) / 2.0))
    geometry = (
        0.35 * r2_score
        + 0.20 * slope_score
        + 0.20 * mono_score
        + 0.15 * dy_score
        + 0.10 * quality_score
    )

    return {
        "geometry": float(geometry),
        "slope": float(slope),
        "r2": float(r2),
        "zero_y": float(zero_y),
        "monotonic": float(monotonic_ratio),
        "dy_zero_ratio": float(dy_zero_ratio),
        "median_abs_dy": float(median_abs_dy),
        "bottom_abs_dx": float(bottom_abs_dx),
    }


def init_worker(cache_path: str, count: int) -> None:
    global _WORK_GRAY
    _WORK_GRAY = np.memmap(
        cache_path,
        dtype=np.uint8,
        mode="r",
        shape=(count, GRAY_H, GRAY_W),
    )


def score_candidate(edge: tuple[int, int, float]) -> tuple[Any, ...] | None:
    """worker：对一个候选边计算双目几何和综合分数。"""
    if _WORK_GRAY is None:
        raise RuntimeError("worker 未初始化灰度缓存")
    first, second, cosine = edge
    result = geometry_score(_WORK_GRAY[first], _WORK_GRAY[second])
    if result is None:
        return None

    delta = abs(float(_WORK_MTIME[first] - _WORK_MTIME[second])) if _WORK_MTIME is not None else 0.0
    cosine_score = max(0.0, min(1.0, (cosine - 0.60) / 0.40))
    time_score = math.exp(-delta / 4.0)
    combined = (
        0.64 * result["geometry"]
        + 0.20 * cosine_score
        + 0.16 * time_score
    )
    return (
        first,
        second,
        float(combined),
        float(cosine),
        float(delta),
        result["slope"],
        result["r2"],
        result["zero_y"],
        result["geometry"],
        result["dy_zero_ratio"],
        result["bottom_abs_dx"],
    )


def maximum_matching(edges: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """优先使用 NetworkX 最大权匹配；没有该依赖时使用确定性贪心匹配。"""
    try:
        import networkx as nx  # type: ignore
    except ImportError:
        nx = None

    if nx is not None:
        graph = nx.Graph()
        for edge_index, edge in enumerate(edges):
            graph.add_edge(edge[0], edge[1], weight=edge[2], edge_index=edge_index)
        matching = nx.algorithms.matching.max_weight_matching(
            graph, maxcardinality=False, weight="weight"
        )
        selected = []
        for first, second in matching:
            data = graph[first][second]
            selected.append(edges[data["edge_index"]])
        return selected

    selected = []
    used: set[int] = set()
    for edge in sorted(edges, key=lambda item: (-item[2], item[0], item[1])):
        if edge[0] in used or edge[1] in used:
            continue
        selected.append(edge)
        used.update((edge[0], edge[1]))
    return selected


def timestamp_string(timestamp: float, tz: ZoneInfo | None) -> str:
    second = int(round(timestamp))
    dt = datetime.fromtimestamp(second, tz) if tz else datetime.fromtimestamp(second)
    return dt.strftime("%Y%m%d_%H%M%S")


def write_csv(path: str, fields: list[str], rows: list[dict[str, Any]]) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as fp:
        writer = csv.DictWriter(fp, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def copy_outputs(
    input_dir: str,
    output_dir: str,
    names: list[str],
    mtimes: np.ndarray,
    selected: list[tuple[Any, ...]],
    tz: ZoneInfo | None,
    copy_unmatched: bool,
) -> tuple[int, int]:
    os.makedirs(os.path.join(output_dir, "left"), exist_ok=True)
    os.makedirs(os.path.join(output_dir, "right"), exist_ok=True)
    if copy_unmatched:
        os.makedirs(os.path.join(output_dir, "unmatched"), exist_ok=True)

    used: set[int] = set()
    pair_rows: list[dict[str, Any]] = []
    sortable: list[tuple[float, int, int, tuple[Any, ...]]] = []
    for edge in selected:
        first, second = int(edge[0]), int(edge[1])
        pair_timestamp = (float(mtimes[first]) + float(mtimes[second])) / 2.0
        sortable.append((pair_timestamp, first, second, edge))
    sortable.sort(key=lambda item: (item[0], names[item[1]], names[item[2]]))

    for pair_number, (pair_timestamp, first, second, edge) in enumerate(sortable, start=1):
        # slope > 0 表示 second 是左图；slope < 0 表示 first 是左图。
        slope = float(edge[5])
        left_index, right_index = (second, first) if slope > 0 else (first, second)
        used.update((left_index, right_index))
        stem = f"{timestamp_string(pair_timestamp, tz)}_{pair_number:04d}"
        left_name = stem + "_L" + Path(names[left_index]).suffix.upper()
        right_name = stem + "_R" + Path(names[right_index]).suffix.upper()
        shutil.copy2(
            os.path.join(input_dir, names[left_index]),
            os.path.join(output_dir, "left", left_name),
        )
        shutil.copy2(
            os.path.join(input_dir, names[right_index]),
            os.path.join(output_dir, "right", right_name),
        )
        pair_rows.append(
            {
                "pair_id": f"{pair_number:06d}",
                "pair_timestamp": timestamp_string(pair_timestamp, tz),
                "left_name": left_name,
                "right_name": right_name,
                "left_original": names[left_index],
                "right_original": names[right_index],
                "left_mtime": datetime.fromtimestamp(float(mtimes[left_index])).isoformat(sep=" "),
                "right_mtime": datetime.fromtimestamp(float(mtimes[right_index])).isoformat(sep=" "),
                "delta_seconds": edge[4],
                "combined_score": edge[2],
                "visual_cosine": edge[3],
                "disparity_slope": edge[5],
                "geometry_r2": edge[6],
                "zero_y": edge[7],
                "geometry_score": edge[8],
                "dy_zero_ratio": edge[9],
                "bottom_disparity": edge[10],
                "time_source": "mtime",
            }
        )

    unmatched_rows: list[dict[str, Any]] = []
    for index, name in enumerate(names):
        if index in used:
            continue
        unmatched_name = f"UNMATCHED_{name}"
        if copy_unmatched:
            shutil.copy2(
                os.path.join(input_dir, name),
                os.path.join(output_dir, "unmatched", unmatched_name),
            )
        unmatched_rows.append(
            {
                "original_name": name,
                "mtime": datetime.fromtimestamp(float(mtimes[index])).isoformat(sep=" "),
                "output_name": unmatched_name if copy_unmatched else "",
                "reason": "未找到满足时间窗口和双目几何约束的唯一搭档",
            }
        )

    pair_fields = list(pair_rows[0].keys()) if pair_rows else [
        "pair_id", "pair_timestamp", "left_name", "right_name",
    ]
    write_csv(os.path.join(output_dir, "stereo_pairs.csv"), pair_fields, pair_rows)
    write_csv(
        os.path.join(output_dir, "unmatched.csv"),
        ["original_name", "mtime", "output_name", "reason"],
        unmatched_rows,
    )
    return len(pair_rows), len(unmatched_rows)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="按 mtime + 双目视差恢复左右图并复制到 left/right 目录。"
    )
    parser.add_argument("input_dir", help="原始图片目录")
    parser.add_argument("-o", "--output-dir", default=None, help="输出目录")
    parser.add_argument("--max-delta", type=float, default=10.0, help="左右图最大 mtime 差，默认 10 秒")
    parser.add_argument("--top-k", type=int, default=20, help="每张图保留的相似候选数，默认 20")
    parser.add_argument("--min-cosine", type=float, default=0.68, help="候选最低缩略图余弦相似度，默认 0.68")
    parser.add_argument("--workers", type=int, default=max(1, min(12, os.cpu_count() or 1)), help="匹配 worker 数")
    parser.add_argument("--tz", default=None, help="时间戳时区，如 Asia/Shanghai")
    parser.add_argument("--dry-run", action="store_true", help="只分析和打印统计，不复制文件")
    parser.add_argument("--limit", type=int, default=None, help="只处理前 N 张图片，用于测试")
    parser.add_argument("--keep-cache", action="store_true", help="保留中间灰度缓存")
    parser.add_argument("--copy-unmatched", action="store_true", default=True, help="复制未配对图片（默认开启）")
    args = parser.parse_args()

    input_dir = os.path.abspath(args.input_dir)
    if not os.path.isdir(input_dir):
        print(f"错误：输入目录不存在：{input_dir}", file=sys.stderr)
        return 1
    output_dir = os.path.abspath(
        args.output_dir or (input_dir.rstrip(os.sep) + "_stereo_ordered")
    )
    if output_dir == input_dir:
        print("错误：输出目录不能与输入目录相同。", file=sys.stderr)
        return 1
    if args.max_delta <= 0 or args.top_k <= 0 or not (0.0 <= args.min_cosine <= 1.0):
        print("错误：max-delta、top-k、min-cosine 参数不合法。", file=sys.stderr)
        return 1

    tz = ZoneInfo(args.tz) if args.tz else None
    names = collect_images(input_dir)
    if args.limit is not None:
        names = names[: args.limit]
    if len(names) < 2:
        print("图片数量不足，至少需要两张。")
        return 1

    mtimes = np.asarray(
        [math.floor(os.stat(os.path.join(input_dir, name)).st_mtime) for name in names],
        dtype=np.float64,
    )
    print(f"待处理图片：{len(names)}")
    print(
        "mtime 范围："
        f"{datetime.fromtimestamp(float(mtimes.min()))} ~ "
        f"{datetime.fromtimestamp(float(mtimes.max()))}"
    )
    print("注意：图片没有 EXIF，本次时间来源为 mtime。")

    cache_file = tempfile.NamedTemporaryFile(
        prefix="stereo_exiftime_", suffix=".gray", delete=False
    )
    cache_path = cache_file.name
    cache_file.close()
    try:
        descriptors = build_cache(input_dir, names, cache_path)
        candidates = make_candidates(
            descriptors, mtimes, args.max_delta, args.top_k, args.min_cosine
        )
        print(f"候选边数：{len(candidates)}")
        edge_inputs = [(a, b, cosine) for (a, b), cosine in candidates.items()]
        global _WORK_MTIME
        _WORK_MTIME = mtimes
        with Pool(
            processes=args.workers,
            initializer=init_worker,
            initargs=(cache_path, len(names)),
        ) as pool:
            results = pool.map(score_candidate, edge_inputs, chunksize=100)
        edges = [result for result in results if result is not None]
        print(f"通过双目几何验证的候选边：{len(edges)}")
        if not edges:
            print("未找到可配对图片；不会创建输出图片。", file=sys.stderr)
            return 2

        selected = maximum_matching(edges)
        print(f"一对一匹配结果：{len(selected)} 对，覆盖 {len(selected) * 2} 张图片")
        print(f"未配对：{len(names) - len(selected) * 2} 张图片")

        if args.dry_run:
            print("dry-run：未复制文件、未创建输出清单。")
            for edge in sorted(selected, key=lambda item: (-item[2], item[0], item[1]))[:5]:
                print(
                    f"  {names[edge[0]]} <-> {names[edge[1]]} "
                    f"dt={edge[4]:.0f}s score={edge[2]:.3f} "
                    f"cos={edge[3]:.3f} slope={edge[5]:+.3f} r2={edge[6]:.3f}"
                )
            return 0

        os.makedirs(output_dir, exist_ok=True)
        pair_count, unmatched_count = copy_outputs(
            input_dir, output_dir, names, mtimes, selected, tz, args.copy_unmatched
        )
        print(f"已输出双目对：{pair_count} 对")
        print(f"已输出未配对图片：{unmatched_count} 张")
        print(f"输出目录：{output_dir}")
        print(f"配对清单：{os.path.join(output_dir, 'stereo_pairs.csv')}")
        print(f"未配对清单：{os.path.join(output_dir, 'unmatched.csv')}")
        return 0
    finally:
        if not args.keep_cache:
            try:
                os.unlink(cache_path)
            except FileNotFoundError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
