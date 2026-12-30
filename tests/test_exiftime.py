import csv
import os
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from exiftime import build_plan, collect_images, write_manifest


class CollectImagesTests(unittest.TestCase):
    def test_non_recursive_filters_extensions_case_insensitively_and_sorts_names(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "b.PNG").touch()
            (root / "a.jpg").touch()
            (root / "notes.txt").touch()
            nested = root / "nested"
            nested.mkdir()
            (nested / "c.webp").touch()

            result = collect_images(str(root), recursive=False)

            self.assertEqual(result, ["a.jpg", "b.PNG"])

    def test_recursive_collects_nested_images_as_relative_paths(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "b.PNG").touch()
            (root / "a.jpg").touch()
            (root / "notes.txt").touch()
            nested = root / "nested"
            nested.mkdir()
            (nested / "c.webp").touch()

            result = collect_images(str(root), recursive=True)
            expected_nested_path = str(Path("nested") / "c.webp")

            self.assertEqual(
                result,
                ["a.jpg", "b.PNG", expected_nested_path],
            )
            
    def test_empty_directory_returns_no_images(self):
        with TemporaryDirectory() as temp_dir:
            self.assertEqual(collect_images(temp_dir, recursive=False), [])
            self.assertEqual(collect_images(temp_dir, recursive=True), [])

    def test_heic_and_heif_are_collected_case_insensitively(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "a.HEIC").touch()
            (root / "b.heif").touch()

            self.assertEqual(
                collect_images(str(root), recursive=False),
                ["a.HEIC", "b.heif"],
            )

    def test_tif_and_tiff_are_collected(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "a.tif").touch()
            (root / "b.TIFF").touch()

            self.assertEqual(
                collect_images(str(root), recursive=False),
                ["a.tif", "b.TIFF"],
            )

    def test_non_image_files_are_ignored(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "notes.txt").touch()
            (root / "readme.md").touch()
            self.assertEqual(collect_images(str(root), recursive=True), [])


class BuildPlanTests(unittest.TestCase):
    def test_sorts_by_second_then_name_and_numbers_each_second(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            first_second = 1_700_000_000
            next_second = first_second + 1
            timestamps = {
                "a.png": first_second,
                "b.jpg": first_second,
                "c.webp": next_second,
            }
            for name, timestamp in timestamps.items():
                path = root / name
                path.touch()
                os.utime(path, (timestamp, timestamp))

            plan = build_plan(
                str(root),
                ["c.webp", "b.jpg", "a.png"],
                tz=None,
            )

            first_stamp = datetime.fromtimestamp(first_second).strftime(
                "%Y%m%d_%H%M%S"
            )
            next_stamp = datetime.fromtimestamp(next_second).strftime(
                "%Y%m%d_%H%M%S"
            )
            self.assertEqual(
                [entry["original_name"] for entry in plan],
                ["a.png", "b.jpg", "c.webp"],
            )
            self.assertEqual(
                [entry["seq_in_second"] for entry in plan],
                [1, 2, 1],
            )
            self.assertEqual(
                [entry["mtime_ts"] for entry in plan],
                [first_second, first_second, next_second],
            )
            self.assertEqual(
                [entry["new_name"] for entry in plan],
                [
                    f"{first_stamp}_001.png",
                    f"{first_stamp}_002.jpg",
                    f"{next_stamp}_001.webp",
                ],
            )

    def test_same_second_ignores_subsecond_and_orders_by_name(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            base = 1_700_000_000
            # b.jpg 的亚秒 mtime 更早，但同秒内应按原文件名排序
            timestamps = {
                "a.png": base + 0.9,
                "b.jpg": base + 0.1,
            }
            for name, timestamp in timestamps.items():
                path = root / name
                path.touch()
                os.utime(path, (timestamp, timestamp))

            plan = build_plan(str(root), ["b.jpg", "a.png"], tz=None)

            self.assertEqual(
                [entry["original_name"] for entry in plan],
                ["a.png", "b.jpg"],
            )
            self.assertEqual(
                [entry["seq_in_second"] for entry in plan],
                [1, 2],
            )

    def test_empty_input_builds_empty_plan(self):
        with TemporaryDirectory() as temp_dir:
            self.assertEqual(build_plan(temp_dir, [], tz=None), [])

    def test_output_extension_is_lowercased(self):
        with TemporaryDirectory() as temp_dir:
            for name in ("A.JPG", "b.Png"):
                path = Path(temp_dir) / name
                path.write_bytes(b"x")
                os.utime(path, (1704164645, 1704164645))
            plan = build_plan(temp_dir, ["A.JPG", "b.Png"], tz=None)
            self.assertTrue(all(p["new_name"].endswith((".jpg", ".png")) for p in plan))
            self.assertFalse(any(p["new_name"].endswith((".JPG", ".Png")) for p in plan))


class WriteManifestTests(unittest.TestCase):
    def test_writes_ordered_csv_headers_rows_and_utf8_bom(self):
        with TemporaryDirectory() as temp_dir:
            manifest_path = Path(temp_dir) / "rename_map.csv"
            plan = [
                {
                    "original_name": "原图一.jpg",
                    "new_name": "20240102_030405_001.jpg",
                    "mtime": "2024-01-02 03:04:05",
                    "mtime_ts": 1_704_164_645,
                    "seq_in_second": 1,
                    "time_source": "mtime",
                },
                {
                    "original_name": "原图二.png",
                    "new_name": "20240102_030406_001.png",
                    "mtime": "2024-01-02 03:04:06",
                    "mtime_ts": 1_704_164_646,
                    "seq_in_second": 1,
                    "time_source": "mtime",
                },
            ]

            write_manifest(str(manifest_path), plan)

            self.assertTrue(manifest_path.read_bytes().startswith(b"\xef\xbb\xbf"))
            with manifest_path.open("r", newline="", encoding="utf-8-sig") as csv_file:
                reader = csv.DictReader(csv_file)
                self.assertEqual(
                    reader.fieldnames,
                    [
                        "original_name",
                        "new_name",
                        "mtime",
                        "mtime_ts",
                        "seq_in_second",
                        "time_source",
                    ],
                )
                self.assertEqual(
                    list(reader),
                    [
                        {
                            "original_name": "原图一.jpg",
                            "new_name": "20240102_030405_001.jpg",
                            "mtime": "2024-01-02 03:04:05",
                            "mtime_ts": "1704164645",
                            "seq_in_second": "1",
                            "time_source": "mtime",
                        },
                        {
                            "original_name": "原图二.png",
                            "new_name": "20240102_030406_001.png",
                            "mtime": "2024-01-02 03:04:06",
                            "mtime_ts": "1704164646",
                            "seq_in_second": "1",
                            "time_source": "mtime",
                        },
                    ],
                )

    def test_empty_plan_writes_header_only(self):
        with TemporaryDirectory() as temp_dir:
            manifest_path = Path(temp_dir) / "rename_map.csv"
            write_manifest(str(manifest_path), [])
            lines = manifest_path.read_text(encoding="utf-8-sig").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertIn("original_name", lines[0])
            
    
if __name__ == "__main__":
    unittest.main()
