# ExifTime

ExifTime 提供两个命令行工具，始终以文件系统记录的文件修改时间（mtime）整理图片；它不读取或恢复 EXIF 拍摄时间。工具会把图片复制到输出目录，不会重命名或修改输入目录中的原始图片。支持 `.jpg`、`.jpeg`、`.png`、`.bmp`、`.webp`、`.tif` 和 `.tiff` 图片扩展名（不区分大小写）。

## 工具

### `exiftime.py`

按 mtime 对图片排序，并复制到新目录，文件名格式为 `YYYYMMDD_HHMMSS_<序号>.<扩展名>`。同一秒内的图片按原文件名排序编号。运行后还会在输出目录生成 `rename_map.csv`，记录原文件名、新文件名和时间来源。

默认只处理输入目录的第一层；使用 `--recursive` 可递归处理子目录。默认输出目录为输入目录名后加 `_mtime_ordered`。

### `stereo_exiftime.py`

尝试根据 mtime 接近程度、缩略图相似度和双目视差几何关系，为双目图片建立左右配对。它只扫描输入目录的第一层，不递归子目录。配对是基于图像内容的启发式判断，建议检查输出清单和未配对图片，不应把结果视为绝对可靠的相机元数据。

输出目录结构：

```text
output_dir/
├── left/                 # 配对后的左图
├── right/                # 配对后的右图
├── unmatched/            # 未配对图片
├── stereo_pairs.csv      # 配对结果与评分信息
└── unmatched.csv         # 未配对图片及原因
```

如果找不到通过双目几何验证的候选图片，脚本不会输出配对图片，并以状态码 `2` 结束。默认输出目录为输入目录名后加 `_stereo_ordered`。

## 环境要求

- Python 3.10 或更新版本。
- `exiftime.py` 只使用 Python 标准库。
- `stereo_exiftime.py` 需要 NumPy 和 Pillow。可使用以下命令安装：

```bash
python3 -m pip install numpy Pillow
```

- NetworkX 是可选依赖。需要最大权匹配时，可在当前 Python 环境中运行 `python3 -m pip install networkx` 安装；安装后，配对阶段会使用 NetworkX 的最大权匹配，未安装时则自动使用确定性的贪心匹配回退方案。

## 使用方法

先用 `--dry-run` 查看处理摘要和示例映射；确认输入路径及结果符合预期后，再运行正式处理。

### 按 mtime 整理单目图片

```bash
python3 exiftime.py /path/to/images --dry-run
python3 exiftime.py /path/to/images --recursive --tz Asia/Shanghai --output-dir /path/to/ordered
```

上面第二条命令会递归扫描子目录，并把整理结果写入指定的 `/path/to/ordered` 目录。

常用参数：

- `-o`、`--output-dir`：指定输出目录。
- `--recursive`：递归扫描子目录。
- `--tz`：指定用于生成文件名的时区，例如 `Asia/Shanghai`；默认使用系统本地时区。
- `--dry-run`：只显示计划，不复制图片或写入清单。
- `--overwrite`：覆盖输出目录中的同名文件；默认跳过已存在的目标图片。

### 配对双目图片

```bash
python3 stereo_exiftime.py /path/to/stereo_images --dry-run --limit 200
python3 stereo_exiftime.py /path/to/stereo_images --output-dir /path/to/output --workers 4
```

上面第一条命令只处理排序后的前 200 张图片，适合先小规模试运行确认配对效果。

常用参数：

- `-o`、`--output-dir`：指定输出目录。
- `--max-delta`：候选左右图允许的最大 mtime 差，默认 `10` 秒。
- `--top-k`：每张图片保留的相似候选数，默认 `20`。
- `--min-cosine`：候选的最低缩略图余弦相似度，默认 `0.68`。
- `--workers`：匹配 worker 数；默认值根据 CPU 数量自动选择，最多为 `12`。
- `--tz`：指定输出文件名使用的时区。
- `--dry-run`：只分析并显示摘要，不复制图片或写入清单。
- `--limit`：只处理排序后的前 N 张图片，适合小规模试运行。
- `--keep-cache`：保留中间灰度缓存文件；默认在处理结束后删除。

## 注意事项

- 这两个工具以当前文件系统记录的 mtime 为时间来源，不会从图片内容中恢复真实拍摄时间。若图片曾被复制或重新保存，mtime 可能已改变。
- 请为输入和输出使用不同目录；脚本会拒绝把输出目录设为输入目录本身。
- `exiftime.py` 默认跳过已经存在的目标图片；只有指定 `--overwrite` 才会覆盖。
- `stereo_exiftime.py` 的左右配对依赖图像相似度和几何启发式。请抽查 `stereo_pairs.csv`，尤其是在图片纹理少、曝光差异大或左右图时间差较大的数据集上。
- 建议先对少量图片使用 `--dry-run` 或 `--limit`，并将输出写入新目录。

## 开发与测试

运行单元测试（只依赖 Python 标准库，测试文件位于 `tests/test_exiftime.py`）：

```bash
python3 -m unittest discover -s tests -v
```
运行测试前请先进入仓库根目录。
