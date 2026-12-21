#!/usr/bin/env python3
"""Tests for tools/gcode_motion_check.py (stdlib unittest, no external deps).

Run from the repo root:  python -m unittest discover -s scripts/tests -v
"""

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))

import gcode_motion_check as gmc  # noqa: E402

# A clean B/C move: linear travel with small rotary changes while extruding.
CLEAN = """G90
M83
G1 X0 Y0 Z0.2 B0 C0 F3000
G1 X10 Y0 E0.4
G1 X20 Y0 E0.4
G1 X20 Y10 E0.4
G1 X10 Y10 B2 E0.4
G1 X0 Y10 C5 E0.4
G0 X0 Y0
"""

# One problem per rule; the comment on each line names the rule it must trigger.
BROKEN = """G90
M83
G1 X0 Y0 Z0.2 B0 C0 F3000
G1 X10 Y0 E0.4
G1 X20 Y0 E0.4
G1 X30 Y0 E0.4
G1 B-150 F3000
G1 B0
G1 C30 E0.2
G1 X30.5 C60 E0.02
G1 X31.5 C85 E0.04
G1 X40 Y0 C300
G0 X50 E0.5
G1 X60 E5
G1 X70 C320 E0.4 F60000
"""
# line 7:  B-150, below an M208 minimum of -130    -> axis_limit (only with limits)
# line 9:  extrudes while only C turns               -> rotate_extrude
# line 10: C 30 deg over 0.5 mm                      -> rotary_per_mm
# line 12: C turns 215 deg in one move               -> wrap
# line 13: G0 that extrudes                          -> rapid_extrude
# line 14: E/mm far over the file's median           -> extrusion_per_mm
# line 15: C rate over M203 C7200                    -> rotary_speed (only with speeds)


class MotionCheckTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="motion-check-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, name, text):
        path = os.path.join(self.dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def run_check(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = gmc.main([str(a) for a in args])
        return code, out.getvalue()

    def sys_folder(self):
        # config.g reaches the limits through M98 and a {global.*} value, as a real sys folder does.
        self.write("sys/config.g", 'global bmin = -130\nM98 P"axes.g"\n')
        self.write("sys/axes.g", "M208 S1 B{global.bmin} C-360\nM208 B30 C360\nM203 X12000 Y12000 Z600 B3600 C7200\n")
        return os.path.join(self.dir, "sys")

    def test_clean_file_passes(self):
        code, out = self.run_check(self.write("clean.gcode", CLEAN))
        self.assertEqual(code, 0, out)
        self.assertIn("NO ISSUES", out)

    def test_each_rule_flags_its_line(self):
        code, out = self.run_check(self.write("broken.gcode", BROKEN))
        self.assertEqual(code, 1, out)  # rotate_extrude is an error
        self.assertIn("ERROR rotate_extrude: 1 move(s), lines 9", out)
        self.assertIn("WARNING rotary_per_mm: 2 move(s), lines 10-11", out)
        self.assertIn("WARNING wrap: 1 move(s), lines 12", out)
        self.assertIn("WARNING rapid_extrude: 1 move(s), lines 13", out)
        self.assertIn("WARNING extrusion_per_mm: 1 move(s), lines 14", out)
        # Without limits or speeds, those rules have nothing to check against.
        self.assertNotIn("axis_limit", out)
        self.assertNotIn("rotary_speed", out)

    def test_config_folder_limits_and_speeds(self):
        code, out = self.run_check(self.write("broken.gcode", BROKEN), "--config", self.sys_folder())
        self.assertEqual(code, 1, out)
        self.assertIn("B: limits -130.0 .. 30.0, max speed 3600.0", out)
        self.assertIn("line 7: B-150 below the minimum -130", out)
        self.assertIn("WARNING rotary_speed: 4 move(s), lines 10-12, 15", out)

    def test_limit_option_overrides_config(self):
        code, out = self.run_check(self.write("broken.gcode", BROKEN), "--config", self.sys_folder(),
                                   "--limit", "B=-200:30")
        self.assertIn("B: limits -200.0 .. 30.0", out)
        self.assertNotIn("axis_limit", out)
        self.assertEqual(code, 1, out)  # rotate_extrude is still an error


if __name__ == "__main__":
    unittest.main()
