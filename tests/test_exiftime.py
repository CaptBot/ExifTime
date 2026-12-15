import os
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from exiftime import build_plan, collect_images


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


if __name__ == "__main__":
    unittest.main()
