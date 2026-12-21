#!/usr/bin/env python3
"""Post-slice motion check for multiplanar G-code with rotary axes (standalone).

The hotend collision check (gcode_collision_check.py) asks whether the head hits the part. This script
asks the other question about the same file: whether the moves themselves are ones the machine can make
cleanly. It reads an exported file and, optionally, the printer's RepRapFirmware config, and reports:

  axis_limit       error    a rotary word (A/B/C) outside the M208 limits (or --limit). X/Y/Z are
                            checked only with --check-xyz: B/C output writes the nozzle tip in the BED
                            frame (RepRapFirmware does the 5-axis compensation), so its X/Y/Z are not
                            machine positions. A/C output (TrunnionAC) is in machine coordinates.
  rotate_extrude   error    a move that changes a rotary axis and extrudes but moves no linear axis:
                            the nozzle sits still while the table swings, which leaves a blob.
  rotary_per_mm    warn/err an extruding move that turns a rotary axis by more than --warn-deg-per-mm
                            (--err-deg-per-mm) per mm of linear travel. Near a rotary singularity (C on
                            a near-vertical tool, or the tip close to the C axis) a short move asks for
                            a large swing, and the firmware slows the move to the rotary axis's speed.
  rotary_speed     warning  the rotary rate a move asks for is over that axis's M203 limit. The firmware
                            slows the move rather than faulting; the warning says where it does.
  wrap             warning  one move turns a rotary axis by more than --wrap-deg (default 180): the long
                            way round, usually an angle that should have been unwound.
  rapid_extrude    warning  G0 with E > 0.
  extrusion_per_mm warning  an extruding move whose E per mm is over --flow-factor times the file's
                            median (or under 1/--flow-factor of it), for moves of at least --min-len mm.

Feed rates are G94 (units per minute): for a move with linear motion F is the linear speed, for a
rotary-only move it is degrees per minute -- RepRapFirmware's rule. Relative (M83) and absolute (M82)
extrusion, G90/G91 and G92 are followed; G2/G3 arcs count as their chord, which only matters for
extrusion_per_mm on arc-fitted files.

--config is a RepRapFirmware sys folder or a config.g in one. config.g is read with the files it calls
through M98 P"..." (same folder); M208 (min with S1, max otherwise, or the X<min>:<max> form) and M203
(mm/min, deg/min for rotary axes) are taken from the last line that sets each axis. Values may use
{global.NAME} with + and -; anything else is skipped with a note.

    python tools/gcode_motion_check.py plate_1.gcode [--config sys/] [--limit B=-130:30 --limit C=-360:360]
        [--check-xyz] [--warn-deg-per-mm 20] [--err-deg-per-mm 60] [--examples 5]
Exit 1 if any error.
"""
import argparse
import math
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path

WORD = re.compile(r"([XYZABCEF])\s*(-?(?:\d+\.?\d*|\.\d+))", re.I)
HEAD = re.compile(r"\s*([GM]\d+)", re.I)
ARG = re.compile(r'(?:[^\s{"]|\{[^}]*\}|"[^"]*")+')   # one word; {...} and "..." may hold spaces
LINEAR, ROTARY = "XYZ", "ABC"
TOKEN = re.compile(r"\s*(global\.\w+|\d+\.?\d*|\.\d+|[+-])")


# ---------------------------------------------------------------- RepRapFirmware config

def evaluate(expr, glob):
    """Numbers, global.NAME, + and - (leading sign allowed). Anything else raises ValueError."""
    expr = expr.strip().strip("{}").strip()
    pos, toks = 0, []
    while pos < len(expr):
        m = TOKEN.match(expr, pos)
        if not m:
            raise ValueError(f"unsupported expression {expr!r}")
        toks.append(m.group(1))
        pos = m.end()
    total, sign, expect_term = 0.0, 1, True
    for t in toks:
        if t in "+-":
            sign = (sign if expect_term else 1) * (1 if t == "+" else -1)
            expect_term = True
            continue
        if not expect_term:
            raise ValueError(f"unsupported expression {expr!r}")
        if t.startswith("global."):
            if t[7:] not in glob:
                raise ValueError(f"unknown global {t!r}")
            total += sign * glob[t[7:]]
        else:
            total += sign * float(t)
        sign, expect_term = 1, False
    if expect_term:
        raise ValueError(f"unsupported expression {expr!r}")
    return total


def load_config(path, notes):
    """Return (minima, maxima, max_speed) from config.g and the files it M98-calls."""
    p = Path(path)
    cfg = p / "config.g" if p.is_dir() else p
    glob, mn, mx, speed, seen = {}, {}, {}, {}, set()

    def read(f):
        if f in seen or not f.is_file():
            if not f.is_file():
                notes.append(f"config: {f.name} not found, skipped")
            return
        seen.add(f)
        for ln, raw in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            line = raw.split(";", 1)[0].strip()
            m = re.match(r"(?:global\s+|set\s+global\.)(\w+)\s*=\s*(.+)", line)
            if m:
                try:
                    glob[m.group(1)] = evaluate(m.group(2), glob)
                except ValueError:
                    pass                 # a non-numeric global; only numeric ones feed limits
                continue
            parts = ARG.findall(line)
            if not parts:
                continue
            cmd, args = parts[0].upper(), parts[1:]
            if cmd == "M98":
                m = re.search(r'P"([^"]+)"', line)
                if m:
                    rel = m.group(1).lstrip("/")      # "/sys/axes.g", "axes.g" and "sub/x.g" all sit under sys
                    read(cfg.parent / (rel[4:] if rel.lower().startswith("sys/") else rel))
                continue
            if cmd not in ("M208", "M203"):
                continue
            low = any(a.upper() == "S1" for a in args)
            for a in args:
                k = a[0].upper()
                if k not in LINEAR + ROTARY:
                    continue
                try:
                    if cmd == "M203":
                        speed[k] = evaluate(a[1:], glob)
                    elif ":" in a:
                        lo, hi = a[1:].split(":", 1)
                        mn[k], mx[k] = evaluate(lo, glob), evaluate(hi, glob)
                    else:
                        (mn if low else mx)[k] = evaluate(a[1:], glob)
                except ValueError as e:
                    notes.append(f"config: {f.name}:{ln} {cmd} {a}: {e}, skipped")

    read(cfg)
    return mn, mx, speed


# ---------------------------------------------------------------- G-code

def parse(path):
    """One record per G0/G1/G2/G3 line: line number, rapid flag, start/end of every axis, E, F."""
    pos = {k: None for k in LINEAR + ROTARY}
    rel_xyz = rel_e = False
    e_mode_set = False             # once M82/M83 is seen, G90/G91 no longer change the E mode
    e_abs = 0.0
    feed = None
    moves = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for ln, line in enumerate(f, 1):
            code = line.split(";", 1)[0].strip()
            if not code:
                continue
            hm = HEAD.match(code)
            if not hm:
                continue
            head = hm.group(1).upper()
            head = head[0] + str(int(head[1:]))      # G01 -> G1
            if head in ("G90", "G91"):
                rel_xyz = head == "G91"
                if not e_mode_set:
                    rel_e = rel_xyz
                continue
            if head in ("M82", "M83"):
                rel_e, e_mode_set = head == "M83", True
                continue
            words = {k.upper(): float(v) for k, v in WORD.findall(code[hm.end():])}
            if head == "G92":
                for k, v in words.items():
                    if k == "E":
                        e_abs = v
                    elif k in pos:
                        pos[k] = v
                continue
            if head == "G28":                       # homed axes: unknown until a move sets them
                for k in [k for k in words if k in pos] or list(pos):
                    pos[k] = None
                continue
            if head not in ("G0", "G1", "G2", "G3"):
                continue
            if "F" in words:
                feed = words["F"]
            start = dict(pos)
            for k in LINEAR + ROTARY:
                if k in words:
                    pos[k] = (pos[k] or 0.0) + words[k] if rel_xyz else words[k]
            de = 0.0
            if "E" in words:
                de = words["E"] if rel_e else words["E"] - e_abs
                e_abs = e_abs + de if rel_e else words["E"]
            moves.append({"line": ln, "rapid": head == "G0", "start": start, "end": dict(pos),
                          "e": de, "f": feed, "words": set(words)})
    return moves


def delta(m, axes):
    d = {}
    for k in axes:
        a, b = m["start"][k], m["end"][k]
        d[k] = 0.0 if a is None or b is None else b - a
    return d


# ---------------------------------------------------------------- rules

def check(moves, mn, mx, speed, a):
    issues = []                   # (rule, severity, line, message)
    lin_lens = []
    flows = []
    for m in moves:
        dl, dr = delta(m, LINEAR), delta(m, ROTARY)
        length = math.sqrt(sum(v * v for v in dl.values()))
        turn = {k: abs(v) for k, v in dr.items() if abs(v) > 1e-9}
        extruding = m["e"] > 1e-9
        ln = m["line"]

        limit_axes = ROTARY + (LINEAR if a.check_xyz else "")
        for k in limit_axes:
            v = m["end"][k]
            if v is None or k not in m["words"]:
                continue
            if k in mn and v < mn[k] - 1e-6:
                issues.append(("axis_limit", "error", ln, f"{k}{v:g} below the minimum {mn[k]:g}"))
            if k in mx and v > mx[k] + 1e-6:
                issues.append(("axis_limit", "error", ln, f"{k}{v:g} above the maximum {mx[k]:g}"))

        if m["rapid"] and extruding:
            issues.append(("rapid_extrude", "warning", ln, f"G0 extrudes E{m['e']:.4g}"))

        for k, t in turn.items():
            if t > a.wrap_deg:
                issues.append(("wrap", "warning", ln, f"{k} turns {t:.1f} deg in one move"))

        if turn and extruding and length < 1e-6:
            issues.append(("rotate_extrude", "error", ln,
                           f"extrudes E{m['e']:.4g} while turning {', '.join(f'{k} {t:.1f} deg' for k, t in turn.items())} with no linear motion"))

        if turn and extruding and length >= 1e-6:
            k, t = max(turn.items(), key=lambda kv: kv[1])
            rate = t / length
            if rate > a.err_deg_per_mm:
                issues.append(("rotary_per_mm", "error", ln, f"{k} turns {rate:.0f} deg per mm of travel ({t:.1f} deg over {length:.3f} mm)"))
            elif rate > a.warn_deg_per_mm:
                issues.append(("rotary_per_mm", "warning", ln, f"{k} turns {rate:.0f} deg per mm of travel ({t:.1f} deg over {length:.3f} mm)"))

        if turn and m["f"]:
            # rotary-only move: F applies to the combined rotary distance, as it does to linear axes
            dist = length if length >= 1e-6 else math.sqrt(sum(t * t for t in turn.values()))
            minutes = dist / m["f"]
            for k, t in turn.items():
                if k in speed and minutes > 0 and t / minutes > speed[k] * (1 + 1e-6):
                    issues.append(("rotary_speed", "warning", ln,
                                   f"{k} asked for {t / minutes:.0f} deg/min, M203 limit {speed[k]:g} (the firmware slows this move)"))

        if extruding and not m["rapid"] and length >= a.min_len:
            flows.append((m["e"] / length, ln))

    if flows:
        med = float(statistics.median([f for f, _ in flows]))
        if med > 0:
            for f, ln in flows:
                if f > med * a.flow_factor or f < med / a.flow_factor:
                    issues.append(("extrusion_per_mm", "warning", ln,
                                   f"E/mm {f:.4g} vs file median {med:.4g} ({f / med:.2f}x)"))
    return issues


def ranges(lines):
    """[3, 4, 5, 9] -> '3-5, 9'"""
    out, start, prev = [], None, None
    for x in sorted(lines):
        if start is None:
            start = prev = x
        elif x == prev + 1:
            prev = x
        else:
            out.append(f"{start}-{prev}" if prev > start else f"{start}")
            start = prev = x
    if start is not None:
        out.append(f"{start}-{prev}" if prev > start else f"{start}")
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("gcode")
    ap.add_argument("--config", help="RepRapFirmware sys folder or config.g: M208 limits, M203 speeds")
    ap.add_argument("--limit", action="append", default=[], metavar="AXIS=MIN:MAX", help="axis limit, overrides --config")
    ap.add_argument("--check-xyz", action="store_true", help="also check X/Y/Z limits (machine-coordinate output, e.g. A/C)")
    ap.add_argument("--warn-deg-per-mm", type=float, default=20.0)
    ap.add_argument("--err-deg-per-mm", type=float, default=60.0)
    ap.add_argument("--wrap-deg", type=float, default=180.0)
    ap.add_argument("--flow-factor", type=float, default=3.0)
    ap.add_argument("--min-len", type=float, default=0.2, help="shortest move counted by extrusion_per_mm, mm")
    ap.add_argument("--examples", type=int, default=5, help="messages shown per rule")
    a = ap.parse_args(argv)

    notes = []
    mn, mx, speed = load_config(a.config, notes) if a.config else ({}, {}, {})
    for spec in a.limit:
        m = re.fullmatch(r"([XYZABC])=(-?(?:\d+\.?\d*|\.\d+)):(-?(?:\d+\.?\d*|\.\d+))", spec.strip(), re.I)
        if not m:
            ap.error(f"--limit takes AXIS=MIN:MAX, got {spec!r}")
        mn[m.group(1).upper()], mx[m.group(1).upper()] = float(m.group(2)), float(m.group(3))

    moves = parse(a.gcode)
    used = sorted(k for k in ROTARY if any(k in mv["words"] for mv in moves))
    print(f"{a.gcode}: {len(moves)} moves, rotary axes used: {', '.join(used) or 'none'}")
    for k in sorted(set(mn) | set(mx) | set(speed)):
        print(f"  {k}: limits {mn.get(k, '-')} .. {mx.get(k, '-')}, max speed {speed.get(k, '-')}")
    for n in notes:
        print(f"  note: {n}")

    issues = check(moves, mn, mx, speed, a)
    by_rule = defaultdict(list)
    for it in issues:
        by_rule[(it[1], it[0])].append(it)
    print()
    if not issues:
        print("NO ISSUES")
        return 0
    errors = 0
    for (sev, rule), items in sorted(by_rule.items(), key=lambda kv: (kv[0][0] != "error", kv[0][1])):
        errors += len(items) if sev == "error" else 0
        spans = ranges({it[2] for it in items})
        print(f"{sev.upper()} {rule}: {len(items)} move(s), lines {', '.join(spans[:12])}{' ...' if len(spans) > 12 else ''}")
        for _, _, ln, msg in items[: a.examples]:
            print(f"    line {ln}: {msg}")
    print()
    print(f"{errors} error(s), {len(issues) - errors} warning(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
