"""
Tests for Windows support (added in 3.1.0): each one guards a place where Windows behaves differently from macOS.
They also run on a Mac (where they prove the Windows safeguards change nothing there), and they are the tests to
read first if something fails on a Windows computer.

  * text encoding      Windows opens text files as cp1252 and pipes print as cp1252, not UTF-8
  * files held open    Windows refuses to overwrite a file that Excel (or a virus scanner) has open
  * wildcards          PowerShell and cmd do not expand calibration_frames\\*_frame*.png the way zsh does
  * image paths        OpenCV cannot open a path with accented letters on Windows
  * window backend     a Python installed without Tcl/Tk shows no window at all

Run from the repository root:
    python -m unittest discover -s tests -v
"""

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import framelib as fl  # noqa: E402

try:
    import cv2
except ImportError:                      # pragma: no cover
    cv2 = None

# Scripts that are not part of the rater workflow (a macOS-only OCR tool and two one-off helpers).
NOT_IN_WORKFLOW = {"measure_suture.py", "add_timestamp.py", "verify_force.py"}


def source_files(include_tests=False):
    files = sorted(ROOT.glob("*.py")) + sorted((ROOT / "examples").glob("*.py"))
    if include_tests:
        files += sorted((ROOT / "tests").glob("*.py"))
    return files


class TestSourceIsWindowsSafe(unittest.TestCase):
    def test_no_character_that_cp1252_cannot_encode(self):
        # Output piped on Windows is encoded as cp1252. An arrow (U+2192) in a print crashed the whole sample run.
        bad = []
        for path in source_files(include_tests=True):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                for ch in line:
                    try:
                        ch.encode("cp1252")
                    except UnicodeEncodeError:
                        bad.append(f"{path.name}:{n} U+{ord(ch):04X}")
        self.assertEqual(bad, [])

    def test_every_text_file_open_names_its_encoding(self):
        # Without encoding= Python on Windows reads and writes cp1252, which garbles any non-ASCII text in a file.
        missing = []
        for path in source_files():
            if path.name in NOT_IN_WORKFLOW:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                f = node.func
                is_builtin_open = isinstance(f, ast.Name) and f.id == "open"
                is_text_io = isinstance(f, ast.Attribute) and f.attr in ("read_text", "write_text")
                if (is_builtin_open or is_text_io) and not any(k.arg == "encoding" for k in node.keywords):
                    missing.append(f"{path.name}:{node.lineno}")
        self.assertEqual(missing, [])

    def test_the_hints_the_programs_print_use_the_interpreter_that_has_the_packages(self):
        # A hint such as "Next: ... calibrate_reference.py" is copied and pasted by the rater. On Windows a bare `python`
        # is not the pipeline's Python (the guide never activates the environment), so every hint goes through PY_CMD.
        import re
        bare = re.compile(r"(Next:|make it with:|ruler frame, once:|each point A to D:|then each point:)\s+python\b")
        offenders = []
        for path in source_files():
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if bare.search(line):
                    offenders.append(f"{path.name}:{n}")
        self.assertEqual(offenders, [])
        self.assertEqual(fl.PY_CMD, ".\\.venv\\Scripts\\python.exe" if os.name == "nt" else "python3")


def run_python(code, **env):
    """Run `code` in a fresh interpreter whose output is a pipe encoded as cp1252, as on Windows. Returns raw bytes."""
    e = {**os.environ, "PYTHONIOENCODING": "cp1252", "MPLBACKEND": "Agg", "PYTHONDONTWRITEBYTECODE": "1", **env}
    return subprocess.run([sys.executable, "-c", code], capture_output=True, cwd=ROOT, env=e, timeout=120)


class TestConsoleNeverCrashes(unittest.TestCase):
    def test_a_character_the_console_cannot_show_prints_as_a_question_mark(self):
        r = run_python("import framelib; print('a\\u2192b')")
        self.assertEqual(r.returncode, 0, r.stderr.decode("cp1252", "replace"))
        self.assertEqual(r.stdout.strip(), b"a?b")

    def test_parse_force_api_works_with_piped_cp1252_output_and_keeps_non_ascii_text(self):
        with tempfile.TemporaryDirectory() as d:
            raw = Path(d) / "CASE1_force_raw.json"
            instrument = "Dr\u00e4ger needle driver \u540d"             # accented and non-Latin: UTF-8 in the file
            raw.write_text(json.dumps({"USM1": [{"x": 1, "y": 0.5, "z": {"instrument": instrument, "sensitivity": "s"}},
                                                {"x": 2, "y": 1.5, "z": {"instrument": instrument, "sensitivity": "s"}}]},
                                      ensure_ascii=False), encoding="utf-8")
            e = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONDONTWRITEBYTECODE": "1"}
            r = subprocess.run([sys.executable, str(ROOT / "parse_force_api.py"), str(raw), "CASE1"],
                               capture_output=True, cwd=d, env=e, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr.decode("cp1252", "replace"))
            import openpyxl
            wb = openpyxl.load_workbook(Path(d) / "CASE1_USM1_force.xlsx")
            values = [row[4].value for row in wb.active.iter_rows(min_row=2)]
            self.assertEqual(values, [instrument, instrument])               # not garbled by a cp1252 round trip
            csv_bytes = (Path(d) / "CASE1_USM1_force.csv").read_bytes()
            self.assertNotIn(b"\r\n", csv_bytes)                              # LF on every system


class TestAnyDv5ForceFile(unittest.TestCase):
    """Force files from any da Vinci 5 case: three shapes that stopped v3.0.0 (the first was reported by a rater)."""

    def run_scripts(self, data, bom=False):
        # The scripts look for their files next to themselves, so they run from a temporary copy of the code and
        # nothing is ever written into the repository folder.
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        work = Path(d.name) / "p"
        shutil.copytree(ROOT, work, ignore=shutil.ignore_patterns("Videos", "__pycache__", "tests", ".git", ".venv"))
        fd = work / "Videos" / "C1" / "force_data"
        fd.mkdir(parents=True)
        (fd / "C1_force_raw.json").write_bytes((b"\xef\xbb\xbf" if bom else b"") + json.dumps(data).encode("utf-8"))
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Study ID"] + [f"Point {p} {side}" for p in "ABCD" for side in ("start", "end")])
        ws.append(["C1", "00:00:03", "00:00:09"] + [None] * 6)
        wb.save(work / "sheet.xlsx")
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "MPLBACKEND": "Agg"}
        parse = subprocess.run([sys.executable, "parse_force_api.py", "Videos/C1/force_data/C1_force_raw.json", "C1"],
                               capture_output=True, text=True, cwd=work, env=env, timeout=120)
        extract = subprocess.run([sys.executable, "extract_point_forces.py", "C1", "--tracking-sheet", "sheet.xlsx"],
                                 capture_output=True, text=True, cwd=work, env=env, timeout=120)
        return work, parse, extract

    @staticmethod
    def arm(n=20, **row):
        return [{"x": i, "y": 0.1 * i, "z": {"instrument": "FFB Lg Needle Driver", "sensitivity": "regular"}, **row}
                for i in range(n)]

    def test_a_null_instrument_is_read_as_no_instrument(self):
        data = {"USM1": self.arm(), "USM2": [], "USM3": [], "USM4": []}
        data["USM1"][3]["z"] = {"instrument": None, "sensitivity": None}
        work, parse, _ = self.run_scripts(data)
        self.assertEqual(parse.returncode, 0, parse.stdout + parse.stderr)
        self.assertIn("20 total entries, 19 with instrument active", parse.stdout)     # the null row is not "active"
        import openpyxl
        wb = openpyxl.load_workbook(work / "Videos" / "C1" / "force_data" / "C1_USM1_force.xlsx")
        self.assertIn(wb.active.cell(row=5, column=5).value, (None, ""))                # the null row: no instrument name
        self.assertEqual(wb.active.cell(row=2, column=5).value, "FFB Lg Needle Driver")

    def test_decimal_time_stamps_do_not_stop_the_program(self):
        data = {"USM1": [{"x": i + 0.5, "y": 0.2, "z": {"instrument": "FFB", "sensitivity": "s"}} for i in range(5)]}
        work, parse, _ = self.run_scripts(data)
        self.assertEqual(parse.returncode, 0, parse.stdout + parse.stderr)
        import openpyxl
        wb = openpyxl.load_workbook(work / "Videos" / "C1" / "force_data" / "C1_USM1_force.xlsx")
        self.assertEqual(wb.active.cell(row=2, column=2).value, 0.5)                     # the raw seconds are kept as they are

    def test_a_byte_order_mark_at_the_start_of_the_file_is_accepted_by_both_programs(self):
        data = {"USM1": self.arm(), "USM3": self.arm()}
        _, parse, extract = self.run_scripts(data, bom=True)
        self.assertEqual(parse.returncode, 0, parse.stdout + parse.stderr)
        self.assertEqual(extract.returncode, 0, extract.stdout + extract.stderr)


class TestFilesHeldOpen(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        patch = mock.patch.multiple(fl, LOCK_RETRY=True, LOCK_DELAY_S=0.0)       # behave as on Windows, without waiting
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_a_brief_lock_is_waited_out(self):
        src, dst = self.dir / "new.txt", self.dir / "target.txt"
        src.write_text("new")
        dst.write_text("old")
        real, calls = os.replace, []

        def flaky(a, b):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError(13, "Access is denied")
            return real(a, b)

        with mock.patch.object(fl.os, "replace", side_effect=flaky):
            fl.replace_file(src, dst)
        self.assertEqual(dst.read_text(), "new")
        self.assertEqual(len(calls), 3)

    def test_a_lasting_lock_gives_one_clear_message_naming_the_file(self):
        src, dst = self.dir / "new.txt", self.dir / "Report open in Excel.xlsx"
        src.write_text("new")
        dst.write_text("old")
        with mock.patch.object(fl.os, "replace", side_effect=PermissionError(13, "Access is denied")):
            with self.assertRaises(fl.FileLockedError) as cm:
                fl.replace_file(src, dst)
        self.assertIn("Cannot save Report open in Excel.xlsx", str(cm.exception))
        self.assertIn("may have it open", str(cm.exception))                    # "Access is denied" is not always a lock
        self.assertIn("permission", str(cm.exception))
        self.assertEqual(dst.read_text(), "old")                                  # nothing was lost

    def test_a_sharing_violation_says_for_certain_that_another_program_has_the_file_open(self):
        locked = PermissionError(13, "The process cannot access the file because it is being used by another process")
        locked.winerror = 32                                                      # ERROR_SHARING_VIOLATION (Windows only)
        with mock.patch.object(fl.os, "replace", side_effect=locked):
            with self.assertRaises(fl.FileLockedError) as cm:
                fl.replace_file(self.dir / "a", self.dir / "b.xlsx")
        self.assertIn("another program has it open", str(cm.exception))
        self.assertNotIn("permission", str(cm.exception))

    def test_off_windows_a_permission_error_is_raised_unchanged_and_not_retried(self):
        # v3.0.0 behaviour on a Mac: a PermissionError is a real permission problem, not a lock.
        src, dst = self.dir / "new.txt", self.dir / "target.txt"
        src.write_text("new")
        dst.write_text("old")
        calls = []

        def denied(a, b):
            calls.append(1)
            raise PermissionError(13, "Permission denied")

        with mock.patch.object(fl, "LOCK_RETRY", False), mock.patch.object(fl.os, "replace", side_effect=denied):
            with self.assertRaises(PermissionError) as cm:
                fl.replace_file(src, dst)
        self.assertNotIsInstance(cm.exception, fl.FileLockedError)
        self.assertEqual(len(calls), 1)
        with mock.patch.object(fl, "LOCK_RETRY", False):
            with self.assertRaises(PermissionError) as cm2:
                with fl.explain_locked(self.dir / "x.xlsx"):
                    raise PermissionError(13, "Permission denied")
        self.assertNotIsInstance(cm2.exception, fl.FileLockedError)

    def test_explain_locked_turns_permission_error_into_the_clear_message_on_windows(self):
        with self.assertRaises(fl.FileLockedError) as cm:
            with fl.explain_locked(self.dir / "Hiatal tension patients.xlsx"):
                raise PermissionError(13, "Access is denied")
        self.assertIn("Hiatal tension patients.xlsx", str(cm.exception))

    def test_the_marks_file_never_goes_missing_when_the_final_replace_fails(self):
        # v3.0.0 renamed the marks file to .bak and then moved the new one in: a failure in between left NO marks file.
        path = self.dir / "CASE_frame_marks.json"
        store = fl.MarksStore(path, "CASE")
        store.put("A", 10, {"skipped": False, "distance_mm": 3.2})
        store.save()
        store.put("A", 11, {"skipped": False, "distance_mm": 3.3})

        def fail_final(src, dst):
            raise fl.FileLockedError("locked")

        with mock.patch.object(fl, "replace_file", side_effect=fail_final):
            with self.assertRaises(fl.FileLockedError):
                store.save()
        self.assertTrue(path.exists())                                              # still there
        self.assertEqual(sorted(json.loads(path.read_text(encoding="utf-8"))["points"]["A"]["frames"]), ["10"])
        self.assertTrue(path.with_name(path.name + ".bak").exists())
        store.save()                                                                # the next click saves everything
        self.assertEqual(sorted(json.loads(path.read_text(encoding="utf-8"))["points"]["A"]["frames"]), ["10", "11"])

    def test_marks_file_is_written_with_unix_line_endings(self):
        path = self.dir / "CASE_frame_marks.json"
        store = fl.MarksStore(path, "CASE")
        store.save()
        self.assertNotIn(b"\r", path.read_bytes())


class TestWildcards(unittest.TestCase):
    def test_a_name_that_exists_or_has_no_wildcard_is_left_alone(self):
        with tempfile.TemporaryDirectory() as d:
            one = Path(d) / "a_frame[1].png"                                     # [ is a legal file-name character
            one.write_bytes(b"x")
            self.assertEqual(fl.expand_path_pattern(str(one)), str(one))
            self.assertEqual(fl.expand_path_pattern("plain.png"), "plain.png")

    def test_one_match_is_used(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "CASE_ruler_frame150.png").write_bytes(b"x")
            got = fl.expand_path_pattern(str(Path(d) / "CASE_ruler_frame*.png"))
            self.assertEqual(Path(got).name, "CASE_ruler_frame150.png")

    def test_a_folder_name_with_square_brackets_is_not_read_as_a_pattern(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / "case [1] frames"
            folder.mkdir()
            (folder / "CASE_ruler_frame150.png").write_bytes(b"x")
            got = fl.expand_path_pattern(str(folder / "CASE_ruler_frame*.png"))
            self.assertEqual(Path(got).name, "CASE_ruler_frame150.png")

    def test_no_match_and_several_matches_stop_with_advice(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(SystemExit) as none:
                fl.expand_path_pattern(str(Path(d) / "nothing*.png"))
            self.assertIn("no file matches", str(none.exception))
            for k in (150, 300):
                (Path(d) / f"CASE_A_frame{k}.png").write_bytes(b"x")
            with self.assertRaises(SystemExit) as many:
                fl.expand_path_pattern(str(Path(d) / "CASE_A_frame*.png"))
            self.assertIn("Next:", str(many.exception))
            self.assertIn("CASE_A_frame150.png", str(many.exception))


@unittest.skipUnless(cv2, "OpenCV is not installed")
class TestImagePaths(unittest.TestCase):
    def test_reads_a_path_with_accented_and_non_latin_letters_identically_to_cv2_imread(self):
        rng = np.random.default_rng(1)
        img = rng.integers(0, 256, (40, 60, 3), dtype=np.uint8)
        with tempfile.TemporaryDirectory() as d:
            plain = Path(d) / "plain.png"
            odd_dir = Path(d) / "M\u00fcller \u540d\u524d"
            odd_dir.mkdir()
            odd = odd_dir / "caf\u00e9 frame.png"
            cv2.imwrite(str(plain), img)
            odd.write_bytes(plain.read_bytes())
            self.assertTrue(np.array_equal(fl.imread_any_path(odd), cv2.imread(str(plain))))
            self.assertTrue(np.array_equal(fl.imread_any_path(odd, cv2.IMREAD_GRAYSCALE),
                                           cv2.imread(str(plain), cv2.IMREAD_GRAYSCALE)))

    def test_a_missing_or_empty_file_is_none(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(fl.imread_any_path(Path(d) / "missing.png"))
            (Path(d) / "empty.png").write_bytes(b"")
            self.assertIsNone(fl.imread_any_path(Path(d) / "empty.png"))


class TestWindowBackend(unittest.TestCase):
    def test_a_backend_without_a_window_stops_with_advice(self):
        env = {k: v for k, v in os.environ.items() if k != "MPLBACKEND"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("matplotlib.get_backend", return_value="agg"):
            with self.assertRaises(SystemExit) as cm:
                fl.require_window_backend()
        self.assertIn("no window can be shown", str(cm.exception))

    def test_the_message_fits_the_system(self):
        self.assertIn("tcl/tk and IDLE", fl._no_window_message("agg", windows=True))
        mac_or_linux = fl._no_window_message("agg", windows=False)
        self.assertIn("MPLBACKEND", mac_or_linux)
        self.assertNotIn("installer", mac_or_linux)

    def test_a_window_backend_passes(self):
        env = {k: v for k, v in os.environ.items() if k != "MPLBACKEND"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("matplotlib.get_backend", return_value="TkAgg"):
            self.assertIsNone(fl.require_window_backend())

    def test_a_backend_chosen_on_purpose_is_respected(self):
        with mock.patch.dict(os.environ, {"MPLBACKEND": "Agg"}):
            self.assertIsNone(fl.require_window_backend())


if __name__ == "__main__":
    unittest.main()
