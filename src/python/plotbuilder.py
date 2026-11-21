#!/usr/bin/python3
# -*- coding: utf-8 -*-
#
# Plot Bridge — plotbuilder (external builder).
# Copyright (C) 2026 mdoksa76
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. See <https://www.gnu.org/licenses/>.
"""
plotbuilder.py — plot builder za LibreOffice "plot most".

Koristi symplot jezgru (sympy parser s implicitnim množenjem, singulariteti,
derivacije, nultočke, ekstremi) za obradu izraza, a crta kroz matplotlib
u SVG/PNG. Ne ovisi o LibreOfficeu — poziva se kao vanjski proces iz .oxt
omotača, a može se i samostalno testirati iz terminala.

Struktura: dvije "jezgre" dijele zajednička svojstva unutar svoje dimenzije,
a svaki tip (kind) je tanka nadogradnja na pripadnu jezgru:
    core2d() — zajedničko za sve 2D tipove (osi, grid, naslov, legenda)
    core3d() — zajedničko za sve 3D tipove (tri osi, pogled, naslov)
    build_2d()      — 2D funkcije (kind "2d", default)
    build_3d()      — 3D ploha z = f(x, y) (kind "3d")
Dispatcher po spec["kind"] bira tip.

ULAZ:  JSON spec (stdin ili --spec datoteka)
IZLAZ: SVG/PNG datoteka + JSON izvještaj na stdout

Spec (JSON) — zajednička polja (sva s defaultima):
{
  "kind": "2d",                   # "2d" | "3d"
  "title": "", "format": "svg",   # "svg" | "png"
  "width": 16.0, "height": 10.0,  # cm
  "dpi": 150,
  "grid": { "major": true, "minor": false,
            "x_major": null, "x_minor": null,
            "y_major": null, "y_minor": null },
  "out": "/putanja/bez/ekstenzije"
}

2D dodatno:
  "functions": ["sin(x)", "cos(x)"],   # 1+ izraza u x
  "xrange": [-10, 10], "yrange": null, # null = auto
  "samples": 800, "xlabel": "x", "ylabel": "y", "legend": true,
  "analyze": { "roots":false,"extrema":false,"singularities":false,"derivatives":0 }

3D dodatno:
  "function3d": "sin(sqrt(x^2+y^2))",  # jedan izraz u x i y
  "xrange": [-5,5], "yrange": [-5,5],  # domena (obje potrebne)
  "samples": 60,                       # mreža samples x samples
  "xlabel":"x","ylabel":"y","zlabel":"z",
  "cmap": "viridis",                   # matplotlib colormap
  "elev": 30, "azim": -60,             # kut gledanja
  "colorbar": true

REPORT (stdout JSON): {"ok": true, "path": "...", "format": "svg", "n": N}
                      {"ok": false, "error": "..."}
"""

import sys
import os
import re
import json
import argparse

import numpy as np

# matplotlib bez GUI backenda
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.colors
import matplotlib.patches
import matplotlib.lines
from matplotlib.ticker import MultipleLocator, AutoMinorLocator
from mpl_toolkits.mplot3d import Axes3D  # noqa: F401  (registrira 3d projekciju)

# ---- symplot jezgra ------------------------------------------------------
_SYMPLOT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SYMPLOT_DIR not in sys.path:
    sys.path.insert(0, _SYMPLOT_DIR)

try:
    import sympy as sp
    HAVE_SYMPY = True
except Exception:
    HAVE_SYMPY = False

_sym = None
try:
    import symplot as _sym  # noqa: F401
except Exception:
    _sym = None


if HAVE_SYMPY:
    from sympy.parsing.sympy_parser import (
        parse_expr, standard_transformations,
        implicit_multiplication_application, convert_xor,
    )
    _TRANSFORMS = standard_transformations + (
        implicit_multiplication_application, convert_xor,
    )
    _X = sp.Symbol("x", real=True)
    _Y = sp.Symbol("y", real=True)
    _T = sp.Symbol("t", real=True)      # parametar za parametarske krivulje
    _TH = sp.Symbol("theta", real=True)  # kut za polarne (alias: t)
    _R = sp.Symbol("r", real=True)       # radijus (cilindrični)
    _PHI = sp.Symbol("phi", real=True)   # azimutalni kut (sferni)
    _U = sp.Symbol("u", real=True)       # parametri parametarske plohe
    _V = sp.Symbol("v", real=True)


def _symbol_locals():
    """Lokalni simboli za parser (x, y, t, theta + standardne funkcije)."""
    local = {"x": _X, "y": _Y, "t": _T, "theta": _TH, "r": _R, "phi": _PHI,
             "u": _U, "v": _V}
    for nm in ("pi", "E", "oo", "I"):
        if hasattr(sp, nm):
            local[nm] = getattr(sp, nm)
    for nm in ("sin", "cos", "tan", "asin", "acos", "atan", "atan2",
               "sinh", "cosh", "tanh", "asinh", "acosh", "atanh",
               "exp", "log", "sqrt", "Abs", "sign", "floor", "ceiling",
               "gamma", "zeta", "erf", "erfc", "besselj", "bessely",
               "lambertw", "factorial", "binomial", "Min", "Max",
               "re", "im", "conjugate", "sec", "csc", "cot"):
        if hasattr(sp, nm):
            local[nm] = getattr(sp, nm)
    local["abs"] = sp.Abs
    local["ln"] = sp.log
    local["log10"] = lambda v: sp.log(v) / sp.log(10)
    return local


def _parse(expr_str, allowed):
    """Parse izraz, dopusti samo simbole iz 'allowed' (set sympy simbola)."""
    if not HAVE_SYMPY:
        raise RuntimeError("sympy is required but not available")
    # za 1D x koristi symplot.sym_parse ako postoji (implicitno množenje itd.)
    if allowed == {_X} and _sym is not None and hasattr(_sym, "sym_parse"):
        e = _sym.sym_parse(expr_str)
        if e is None:
            raise ValueError("Cannot parse expression: %s" % expr_str)
    else:
        e = parse_expr(expr_str, local_dict=_symbol_locals(),
                       transformations=_TRANSFORMS, evaluate=True)
    free = e.free_symbols - allowed
    if free:
        names = ", ".join(sorted(str(f) for f in free))
        allow = ", ".join(sorted(str(a) for a in allowed))
        raise ValueError("Unknown symbol(s): %s (allowed: %s)" % (names, allow))
    return e


# --- analiza (temelj za buduće značajke, samo 2D) -------------------------
def analyze_expr(expr, xmin, xmax, opts):
    info = {}
    if not HAVE_SYMPY:
        return info
    want_d = int(opts.get("derivatives", 0) or 0)
    if want_d >= 1:
        try:
            info["d1"] = sp.sstr(sp.simplify(sp.diff(expr, _X)))
        except Exception:
            pass
    if want_d >= 2:
        try:
            info["d2"] = sp.sstr(sp.simplify(sp.diff(expr, _X, 2)))
        except Exception:
            pass
    for key, fn in (("roots", "sym_roots"),
                    ("extrema", "sym_extrema"),
                    ("singularities", "sym_singularities")):
        if opts.get(key):
            try:
                if _sym is not None and hasattr(_sym, fn):
                    info[key] = getattr(_sym, fn)(expr, xmin, xmax)
                else:
                    info[key] = []
            except Exception:
                info[key] = []
    return info


# ==========================================================================
# ZAJEDNIČKE JEZGRE
# ==========================================================================
def _figsize(spec):
    # default 17 x 10.64 cm (omjer 1.6) — dva plota po A4 + prostor za opis
    return (float(spec.get("width", 17.0)) / 2.54,
            float(spec.get("height", 10.64)) / 2.54)


def _out_path(spec, fmt):
    out = spec.get("out")
    if not out:
        raise ValueError("Missing 'out' (output path without extension).")
    return out if out.lower().endswith("." + fmt) else out + "." + fmt


def _save(fig, spec, fmt):
    save_kw = {"format": fmt}
    if fmt == "png":
        save_kw["dpi"] = int(spec.get("dpi", 150))
    path = _out_path(spec, fmt)
    fig.savefig(path, **save_kw)
    plt.close(fig)
    return path


def core2d(ax, spec):
    """Zajedničko za sve 2D tipove: naslov, osi-labele, grid, osi kroz ishodište."""
    title = spec.get("title") or ""
    if title:
        ax.set_title(title)
    xlabel = spec.get("xlabel", "x")
    ylabel = spec.get("ylabel", "y")
    if xlabel:
        ax.set_xlabel(xlabel)
    if ylabel:
        ax.set_ylabel(ylabel)

    grid = spec.get("grid") or {}
    major = bool(grid.get("major", True))
    minor = bool(grid.get("minor", False))
    xmaj, xmin_ = grid.get("x_major"), grid.get("x_minor")
    ymaj, ymin_ = grid.get("y_major"), grid.get("y_minor")
    if xmaj:
        ax.xaxis.set_major_locator(MultipleLocator(float(xmaj)))
    if ymaj:
        ax.yaxis.set_major_locator(MultipleLocator(float(ymaj)))
    if minor:
        ax.xaxis.set_minor_locator(
            MultipleLocator(float(xmin_)) if xmin_ else AutoMinorLocator())
        ax.yaxis.set_minor_locator(
            MultipleLocator(float(ymin_)) if ymin_ else AutoMinorLocator())

    # grid i osi IZA krivulja (da linije nikad ne izgledaju "rezane")
    ax.set_axisbelow(True)
    if major:
        ax.grid(which="major", linewidth=0.6, alpha=0.65, color="#888")
    if minor:
        # isti ton kao major, samo dotted (da se razlikuje kao finiji grid)
        ax.grid(which="minor", linewidth=0.6, alpha=0.65, color="#888",
                linestyle=":")

    ax.axhline(0, color="black", linewidth=0.8)
    ax.axvline(0, color="black", linewidth=0.8)


def core3d(ax, spec):
    """Zajedničko za sve 3D tipove: naslov, tri osi-labele, grid, kut gledanja."""
    title = spec.get("title") or ""
    if title:
        ax.set_title(title)
    ax.set_xlabel(spec.get("xlabel", "x"))
    ax.set_ylabel(spec.get("ylabel", "y"))
    ax.set_zlabel(spec.get("zlabel", "z"))

    # major/minor grid na sve tri osi (3D podržava major; minor preko locatora)
    grid = spec.get("grid") or {}
    major = bool(grid.get("major", True))
    minor = bool(grid.get("minor", False))
    for axis, mj, mn in ((ax.xaxis, grid.get("x_major"), grid.get("x_minor")),
                         (ax.yaxis, grid.get("y_major"), grid.get("y_minor")),
                         (ax.zaxis, grid.get("z_major"), grid.get("z_minor"))):
        if mj:
            axis.set_major_locator(MultipleLocator(float(mj)))
        if minor:
            axis.set_minor_locator(
                MultipleLocator(float(mn)) if mn else AutoMinorLocator())
    ax.grid(bool(major or minor))
    # uskladi ton grida s 2D: major puna, minor dotted, isti ton
    if major:
        for axis in (ax.xaxis, ax.yaxis, ax.zaxis):
            axis._axinfo["grid"].update(
                dict(linewidth=0.6, color="#888", linestyle="-"))
    if minor:
        for axis in (ax.xaxis, ax.yaxis, ax.zaxis):
            try:
                axis.grid(which="minor", linewidth=0.6, color="#888",
                          linestyle=":")
            except Exception:
                pass

    elev = spec.get("elev", 30)
    azim = spec.get("azim", -60)
    try:
        ax.view_init(elev=float(elev), azim=float(azim))
    except Exception:
        pass


# ==========================================================================
# TIPOVI (tanke nadogradnje na jezgru)
# ==========================================================================
def _break_asymptotes(xs, ys):
    """Insert NaN where the curve jumps across a vertical asymptote, so the
    plot doesn't draw a spurious near-vertical connecting line (1/x, tan x…).
    Heuristic: a sign change in y combined with a very steep local slope."""
    ys = np.asarray(ys, dtype=float).copy()
    if ys.size < 3:
        return ys
    dy = np.abs(np.diff(ys))
    finite = dy[np.isfinite(dy)]
    if finite.size == 0:
        return ys
    # threshold: much larger than the typical step
    med = np.median(finite[finite > 0]) if np.any(finite > 0) else 0.0
    thr = max(med * 50.0, (np.nanmax(ys) - np.nanmin(ys)) * 0.5 if
              np.isfinite(np.nanmax(ys)) and np.isfinite(np.nanmin(ys)) else 0.0)
    if thr <= 0:
        return ys
    for i in range(ys.size - 1):
        a, b = ys[i], ys[i + 1]
        if np.isfinite(a) and np.isfinite(b):
            # straddles a pole: opposite signs and a huge jump
            if a * b < 0 and abs(b - a) > thr:
                ys[i + 1] = np.nan
    return ys


def build_2d(spec):
    funcs = spec.get("functions") or []
    if isinstance(funcs, str):
        funcs = [funcs]
    funcs = [s for s in (f.strip() for f in funcs) if s]
    if not funcs:
        raise ValueError("No expression to plot (functions is empty).")

    xr = spec.get("xrange") or [-10.0, 10.0]
    xmin, xmax = float(xr[0]), float(xr[1])
    if not (xmax > xmin):
        raise ValueError("Invalid X range: xmax must be greater than xmin.")
    yr = spec.get("yrange")
    samples = max(50, min(int(spec.get("samples", 800)), 20000))
    legend = bool(spec.get("legend", True))
    analyze = spec.get("analyze") or {}
    fmt = (spec.get("format") or "svg").lower()
    if fmt not in ("svg", "png"):
        raise ValueError("format must be 'svg' or 'png'.")

    fig, ax = plt.subplots(figsize=_figsize(spec))
    xs = np.linspace(xmin, xmax, samples)

    analysis = {}
    n_ok = 0
    for s in funcs:
        # vertical line: "x = c" (c a number or constant expr like pi, 2pi).
        # y = f(x) can't represent a vertical, so draw it with axvline.
        mvert = re.match(r"^\s*x\s*=\s*(.+)$", s, re.IGNORECASE)
        if mvert:
            try:
                cexpr = _parse(mvert.group(1), set())  # no free vars allowed
                if cexpr.free_symbols:
                    raise ValueError("x = … must be a constant (e.g. x = 3).")
                xc = float(cexpr)
                ax.axvline(xc, label=s, linewidth=1.6)
                n_ok += 1
                continue
            except ValueError:
                raise
            except Exception:
                raise ValueError("Could not read vertical line '%s'." % s)
        # allow a leading "y =" for the normal case (y = sin(x) → sin(x)),
        # but keep the original text as the legend label
        label = s
        mh = re.match(r"^\s*y\s*=\s*(.+)$", s, re.IGNORECASE)
        rhs = mh.group(1) if mh else s
        expr = _parse(rhs, {_X})
        f = sp.lambdify(_X, expr, modules=["numpy"])
        with np.errstate(all="ignore"):
            # *ones_like broadcasta konstantu/izraz-bez-x na punu duljinu xs
            # (inače lambdify vrati skalar → "shapes (N,) and (1,)")
            ys = np.asarray(f(xs) * np.ones_like(xs), dtype=float)
            ys = np.where(np.isfinite(ys), ys, np.nan)
        # break the line across vertical asymptotes (e.g. 1/x, tan x):
        # where the slope between neighbours is huge AND the values straddle
        # a pole, insert NaN so matplotlib doesn't draw a fake vertical line
        ys = _break_asymptotes(xs, ys)
        ax.plot(xs, ys, label=label, linewidth=1.6)
        n_ok += 1
        if any(analyze.get(k) for k in ("roots", "extrema", "singularities")) \
                or analyze.get("derivatives"):
            analysis[s] = analyze_expr(expr, xmin, xmax, analyze)

    ax.set_xlim(xmin, xmax)
    if yr:
        ax.set_ylim(float(yr[0]), float(yr[1]))

    core2d(ax, spec)
    if legend and n_ok > 0:
        ax.legend(loc="best", fontsize="small")

    fig.tight_layout()
    path = _save(fig, spec, fmt)
    report = {"ok": True, "path": path, "format": fmt, "n": n_ok}
    if analysis:
        report["analysis"] = analysis
    return report


def _trange(spec, default):
    """Parametarski raspon (t ili theta) iz spec['trange']; default ako prazno."""
    tr = spec.get("trange")
    if tr and tr[0] is not None and tr[1] is not None:
        tmin, tmax = float(tr[0]), float(tr[1])
    else:
        tmin, tmax = default
    if not (tmax > tmin):
        raise ValueError("Invalid parameter range: max must be greater than min.")
    return tmin, tmax


def build_parametric(spec):
    """2D parametarska krivulja x(t), y(t). Prima parove u 'functions' kao
    redove "x_expr ; y_expr" (ili dva odvojena polja preko 'xfunc'/'yfunc')."""
    pairs = []
    # preferirano: lista parova [[x,y], ...]
    for p in (spec.get("pairs") or []):
        if isinstance(p, (list, tuple)) and len(p) >= 2:
            a, b = str(p[0]).strip(), str(p[1]).strip()
            if a and b:
                pairs.append((a, b))
    # back-compat: jedan xfunc/yfunc
    xf = (spec.get("xfunc") or "").strip()
    yf = (spec.get("yfunc") or "").strip()
    if xf and yf:
        pairs.append((xf, yf))
    # back-compat: "x ; y" redovi u functions
    for ln in (spec.get("functions") or []):
        if isinstance(ln, str) and ";" in ln:
            a, b = ln.split(";", 1)
            if a.strip() and b.strip():
                pairs.append((a.strip(), b.strip()))
    if not pairs:
        raise ValueError("Enter at least one curve: both x(t) and y(t).")

    tmin, tmax = _trange(spec, (0.0, 2 * np.pi))
    samples = max(50, min(int(spec.get("samples", 1000)), 40000))
    legend = bool(spec.get("legend", True))
    fmt = (spec.get("format") or "svg").lower()
    if fmt not in ("svg", "png"):
        raise ValueError("format must be 'svg' or 'png'.")

    ts = np.linspace(tmin, tmax, samples)
    fig, ax = plt.subplots(figsize=_figsize(spec))
    n_ok = 0
    for (xs_expr, ys_expr) in pairs:
        ex = _parse(xs_expr, {_T})
        ey = _parse(ys_expr, {_T})
        fx = sp.lambdify(_T, ex, modules=["numpy"])
        fy = sp.lambdify(_T, ey, modules=["numpy"])
        with np.errstate(all="ignore"):
            xv = np.broadcast_to(np.asarray(fx(ts), float), ts.shape)
            yv = np.broadcast_to(np.asarray(fy(ts), float), ts.shape)
            xv = np.where(np.isfinite(xv), xv, np.nan)
            yv = np.where(np.isfinite(yv), yv, np.nan)
        ax.plot(xv, yv, label="(%s, %s)" % (xs_expr, ys_expr), linewidth=1.6)
        n_ok += 1

    xr = spec.get("xrange")
    yr = spec.get("yrange")
    if xr and xr[0] is not None and xr[1] is not None:
        ax.set_xlim(float(xr[0]), float(xr[1]))
    if yr and yr[0] is not None and yr[1] is not None:
        ax.set_ylim(float(yr[0]), float(yr[1]))
    ax.set_aspect("equal", adjustable="datalim")  # krivulje bez izobličenja

    core2d(ax, spec)
    if legend and n_ok > 0:
        ax.legend(loc="best", fontsize="small")
    fig.tight_layout()
    path = _save(fig, spec, fmt)
    return {"ok": True, "path": path, "format": fmt, "n": n_ok}


def build_polar(spec):
    """2D polarna krivulja r(theta). Prima izraze u 'functions' (jedan po redu),
    varijabla theta (alias t). Crta se na polarnoj projekciji."""
    funcs = spec.get("functions") or []
    if isinstance(funcs, str):
        funcs = [funcs]
    funcs = [s for s in (f.strip() for f in funcs) if s]
    if not funcs:
        raise ValueError("Enter r(theta).")

    tmin, tmax = _trange(spec, (0.0, 2 * np.pi))
    samples = max(100, min(int(spec.get("samples", 1500)), 40000))
    legend = bool(spec.get("legend", True))
    fmt = (spec.get("format") or "svg").lower()
    if fmt not in ("svg", "png"):
        raise ValueError("format must be 'svg' or 'png'.")

    # dopustiti negativan r? (default DA — "potpuna" rosa kao Wolfram:
    # točke s r<0 crtaju se kao |r| na kutu θ+π). Ako NE, crta se samo r>=0.
    allow_neg = spec.get("allow_neg_r")
    if allow_neg is None:
        allow_neg = True

    th = np.linspace(tmin, tmax, samples)
    fig = plt.figure(figsize=_figsize(spec))
    ax = fig.add_subplot(111, projection="polar")
    n_ok = 0
    for s in funcs:
        # dopusti i 'theta' i 't' kao varijablu kuta
        expr = _parse(s, {_TH, _T})
        var = _TH if _TH in expr.free_symbols or not expr.free_symbols else \
            (_T if _T in expr.free_symbols else _TH)
        f = sp.lambdify(var, expr, modules=["numpy"])
        with np.errstate(all="ignore"):
            r = np.broadcast_to(np.asarray(f(th), float), th.shape)
            r = np.where(np.isfinite(r), r, np.nan)
        if allow_neg:
            # zrcali negativan r kroz ishodište: |r| na θ+π.
            # matplotlib inače negativan r crta na produženoj radijalnoj osi
            # (pogrešan oblik), pa to radimo sami.
            th_plot = np.where(r < 0, th + np.pi, th)
            r_plot = np.abs(r)
            # prekini liniju na prijelazu predznaka (r==0) da se latice ne
            # spoje ružnom spojnicom kroz ishodište
            sign = np.sign(r)
            brk = np.where(np.diff(sign) != 0)[0] + 1
            th_plot = np.insert(th_plot, brk, np.nan)
            r_plot = np.insert(r_plot, brk, np.nan)
            ax.plot(th_plot, r_plot, label=s, linewidth=1.6)
        else:
            r_pos = np.where(r >= 0, r, np.nan)
            ax.plot(th, r_pos, label=s, linewidth=1.6)
        n_ok += 1

    # --- orientation (default: 0 at right/East, counter-clockwise) ---
    zero_loc = (spec.get("theta_zero") or "E").upper()
    if zero_loc in ("E", "N", "W", "S"):
        try:
            ax.set_theta_zero_location(zero_loc)
        except Exception:
            pass
    direction = (spec.get("theta_dir") or "ccw").lower()
    try:
        ax.set_theta_direction(-1 if direction == "cw" else 1)
    except Exception:
        pass

    # --- radial scale control (avoid an over-cramped scale) ---
    rmax = spec.get("rmax")
    if rmax not in (None, ""):
        try:
            ax.set_rmax(float(rmax))
        except Exception:
            pass
    rstep = spec.get("rstep")
    if rstep not in (None, ""):
        try:
            top = float(rmax) if rmax not in (None, "") else ax.get_rmax()
            ticks = np.arange(float(rstep), top + 1e-9, float(rstep))
            if len(ticks) > 0:
                ax.set_rticks(ticks)
        except Exception:
            pass
    thstep = spec.get("theta_step")  # degrees between angular labels
    if thstep not in (None, ""):
        try:
            ax.set_thetagrids(np.arange(0, 360, float(thstep)))
        except Exception:
            pass

    title = spec.get("title") or ""
    if title:
        ax.set_title(title)
    grid = spec.get("grid") or {}
    ax.grid(bool(grid.get("major", True)))
    if legend and n_ok > 0:
        # place the legend OUTSIDE the circle (to the right) so it never
        # covers the curves — polar plots have no free corner inside
        ax.legend(loc="center left", bbox_to_anchor=(1.08, 0.5),
                  fontsize="small", framealpha=0.9)
    fig.tight_layout()
    path = _save(fig, spec, fmt)
    return {"ok": True, "path": path, "format": fmt, "n": n_ok}


def build_implicit(spec):
    """2D implicitna krivulja F(x, y) = 0, crtana kao contour na razini 0."""
    funcs = spec.get("functions") or []
    if isinstance(funcs, str):
        funcs = [funcs]
    funcs = [s for s in (f.strip() for f in funcs) if s]
    if not funcs:
        raise ValueError("Enter F(x, y)  (the curve is F = 0).")

    xr = spec.get("xrange") or [-10.0, 10.0]
    xmin, xmax = float(xr[0]), float(xr[1])
    yr = spec.get("yrange")
    if yr and yr[0] is not None and yr[1] is not None:
        ymin, ymax = float(yr[0]), float(yr[1])
    else:
        ymin, ymax = xmin, xmax
    if not (xmax > xmin and ymax > ymin):
        raise ValueError("Invalid range: max must be greater than min.")
    # gusta mreža za glatke implicitne krivulje
    samples = max(100, min(int(spec.get("samples", 400)), 1000))
    fmt = (spec.get("format") or "svg").lower()
    if fmt not in ("svg", "png"):
        raise ValueError("format must be 'svg' or 'png'.")

    legend = bool(spec.get("legend", True))
    xs = np.linspace(xmin, xmax, samples)
    ys = np.linspace(ymin, ymax, samples)
    X, Y = np.meshgrid(xs, ys)
    fig, ax = plt.subplots(figsize=_figsize(spec))

    # colour each curve from the standard matplotlib cycle (contour doesn't
    # cycle colours on its own), and build a proxy legend (contour has no
    # legend handles of its own).
    from matplotlib.lines import Line2D
    cycle = plt.rcParams["axes.prop_cycle"].by_key().get("color",
            ["#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd"])
    proxies, labels = [], []
    n_ok = 0
    for i, s in enumerate(funcs):
        # dopusti "lhs = rhs" → F = lhs - rhs
        if "=" in s and "==" not in s:
            lhs, rhs = s.split("=", 1)
            expr = _parse(lhs, {_X, _Y}) - _parse(rhs, {_X, _Y})
        else:
            expr = _parse(s, {_X, _Y})
        f = sp.lambdify((_X, _Y), expr, modules=["numpy"])
        with np.errstate(all="ignore"):
            Z = np.broadcast_to(np.asarray(f(X, Y), float), X.shape)
        col = cycle[i % len(cycle)]
        ax.contour(X, Y, Z, levels=[0], linewidths=1.6, colors=[col])
        proxies.append(Line2D([0], [0], color=col, linewidth=1.6))
        labels.append(s)
        n_ok += 1

    ax.set_xlim(xmin, xmax)
    ax.set_ylim(ymin, ymax)
    ax.set_aspect("equal", adjustable="box")
    core2d(ax, spec)
    if legend and proxies:
        # place outside (right) so it never covers the curves
        ax.legend(proxies, labels, loc="center left",
                  bbox_to_anchor=(1.02, 0.5), fontsize="small", framealpha=0.9)
    fig.tight_layout()
    path = _save(fig, spec, fmt)
    return {"ok": True, "path": path, "format": fmt, "n": n_ok}


def build_3d(spec):
    expr_str = (spec.get("function3d") or "").strip()
    if not expr_str:
        # dopuštamo i da 3D stigne kroz "functions" (prvi izraz)
        funcs = spec.get("functions") or []
        if isinstance(funcs, str):
            funcs = [funcs]
        funcs = [s for s in (f.strip() for f in funcs) if s]
        expr_str = funcs[0] if funcs else ""
    if not expr_str:
        raise ValueError("No surface expression z = f(x, y) given.")

    xr = spec.get("xrange") or [-5.0, 5.0]
    xmin, xmax = float(xr[0]), float(xr[1])
    # ako y raspon nije zadan, preslikaj x raspon (ista duljina/centar)
    yr = spec.get("yrange")
    if yr:
        ymin, ymax = float(yr[0]), float(yr[1])
    else:
        ymin, ymax = xmin, xmax
    if not (xmax > xmin and ymax > ymin):
        raise ValueError("Invalid range: max must be greater than min on both axes.")
    # 3D mreža je samples^2 — drži je razumnom
    samples = max(10, min(int(spec.get("samples", 60)), 200))
    cmap = spec.get("cmap", "viridis")
    colorbar = bool(spec.get("colorbar", True))
    fmt = (spec.get("format") or "svg").lower()
    if fmt not in ("svg", "png"):
        raise ValueError("format must be 'svg' or 'png'.")

    # dopusti izraz koji ovisi samo o x, samo o y, ili o oboje
    expr = _parse(expr_str, {_X, _Y})
    f = sp.lambdify((_X, _Y), expr, modules=["numpy"])

    xs = np.linspace(xmin, xmax, samples)
    ys = np.linspace(ymin, ymax, samples)
    X, Y = np.meshgrid(xs, ys)
    with np.errstate(all="ignore"):
        Zr = f(X, Y)
        # ako izraz ne ovisi o jednoj varijabli, lambdify može vratiti skalar
        # ili 1D niz — broadcastaj na punu 2D mrežu da plot_surface radi
        Z = np.broadcast_to(np.asarray(Zr, dtype=float), X.shape).astype(float)
        Z = np.where(np.isfinite(Z), Z, np.nan)

    return _render_surface3d(spec, X, Y, Z, "z = " + expr_str, cmap, colorbar, fmt)


def _nice_step(span, target_ticks=6):
    """Odaberi 'lijep' korak (1·10^k, 2·10^k, 5·10^k) tako da os ima otprilike
    target_ticks oznaka — izbjegava pregust grid i preklapanje brojki."""
    if not np.isfinite(span) or span <= 0:
        return None
    raw = span / max(1, target_ticks)
    mag = 10.0 ** np.floor(np.log10(raw))
    for m in (1, 2, 5, 10):
        if m * mag >= raw:
            return m * mag
    return 10 * mag


def _nice_limits(data, pad=0.08, target_ticks=6):
    """Iz podataka (array) vrati (lo, hi, major_step): granice uvećane za ~pad
    i zaokružene na višekratnik lijepog koraka. (None,None,None) ako nema
    konačnih vrijednosti."""
    arr = np.asarray(data, float)
    arr = arr[np.isfinite(arr)]
    if arr.size == 0:
        return None, None, None
    lo, hi = float(arr.min()), float(arr.max())
    if hi <= lo:
        hi = lo + 1.0
    span = hi - lo
    lo -= pad * span
    hi += pad * span
    step = _nice_step(hi - lo, target_ticks)
    if step:
        lo = np.floor(lo / step) * step
        hi = np.ceil(hi / step) * step
    return lo, hi, step


def _render_surface3d(spec, X, Y, Z, label, cmap, colorbar, fmt):
    """Shared 3D surface rendering: surface + colorbar + name legend + Z range
    + common axes/view. Used by all 3D surface kinds (cartesian, cylindrical,
    spherical, parametric)."""
    fig = plt.figure(figsize=_figsize(spec))
    ax = fig.add_subplot(111, projection="3d")
    surf = ax.plot_surface(X, Y, Z, cmap=cmap, linewidth=0,
                           antialiased=True, rstride=1, cstride=1)
    if colorbar:
        fig.colorbar(surf, ax=ax, shrink=0.6, aspect=12, pad=0.1)

    # name legend (colorbar still shows the value range by colour)
    if bool(spec.get("legend", True)) and label:
        from matplotlib.lines import Line2D
        proxy = Line2D([0], [0], linestyle="none", marker="s",
                       markersize=9, markerfacecolor=plt.get_cmap(cmap)(0.6),
                       markeredgecolor="none")
        ax.legend([proxy], [label], loc="upper right",
                  bbox_to_anchor=(1.18, 1.02), fontsize="small",
                  framealpha=0.85)

    # graph (cartesian) axis limits:
    #  - user value wins
    #  - empty → auto-fit to the computed surface (padded) with a non-crowded
    #    major step, so labels on the 3D scales don't overlap
    grid = spec.get("grid") or {}
    auto_major = {}
    for key, setter, data, gkey in (
            ("xrange", ax.set_xlim, X, "x_major"),
            ("yrange", ax.set_ylim, Y, "y_major"),
            ("zrange", ax.set_zlim, Z, "z_major")):
        rng = spec.get(key)
        if rng and rng[0] is not None and rng[1] is not None:
            try:
                setter(float(rng[0]), float(rng[1]))
            except Exception:
                pass
        else:
            lo, hi, step = _nice_limits(data)
            if lo is not None:
                setter(lo, hi)
                # only auto-set the step if the user didn't give one
                if not grid.get(gkey):
                    auto_major[gkey] = step
    if auto_major:
        # merge auto steps into a grid copy so core3d uses them
        g2 = dict(grid)
        g2.update(auto_major)
        spec = dict(spec)
        spec["grid"] = g2

    core3d(ax, spec)
    fig.tight_layout()
    path = _save(fig, spec, fmt)
    return {"ok": True, "path": path, "format": fmt, "n": 1}


def _two_ranges(spec, da, db):
    """Vrati ((amin,amax),(bmin,bmax)) za dvije PARAMETARSKE domene ploha.
    Čita param1_range/param2_range (vlastita domenska polja); radi kompatibilnosti
    pada natrag na xrange/yrange ako param ključevi nisu zadani."""
    xr = spec.get("param1_range")
    if xr is None:
        xr = spec.get("xrange")
    yr = spec.get("param2_range")
    if yr is None:
        yr = spec.get("yrange")
    a = (float(xr[0]), float(xr[1])) if (xr and xr[0] is not None
                                         and xr[1] is not None) else da
    b = (float(yr[0]), float(yr[1])) if (yr and yr[0] is not None
                                         and yr[1] is not None) else db
    if not (a[1] > a[0] and b[1] > b[0]):
        raise ValueError("Invalid range: max must be greater than min.")
    return a, b


def build_cylindrical(spec):
    """Cylindrical surface z = f(r, theta):
       x = r cos θ,  y = r sin θ,  z = f(r, θ).  Params: r, θ."""
    s = (spec.get("function3d") or "").strip()
    if not s:
        raise ValueError("Enter a surface z = f(r, theta).")
    (rmin, rmax), (thmin, thmax) = _two_ranges(spec, (0.0, 5.0), (0.0, 2 * np.pi))
    n = max(10, min(int(spec.get("samples", 80)), 200))
    cmap = spec.get("cmap", "viridis")
    fmt = (spec.get("format") or "png").lower()
    if fmt not in ("svg", "png"):
        raise ValueError("format must be 'svg' or 'png'.")

    expr = _parse(s, {_R, _TH})
    fz = sp.lambdify((_R, _TH), expr, modules=["numpy"])
    rr = np.linspace(rmin, rmax, n)
    th = np.linspace(thmin, thmax, n)
    R, TH = np.meshgrid(rr, th)
    X = R * np.cos(TH)
    Y = R * np.sin(TH)
    with np.errstate(all="ignore"):
        Z = np.broadcast_to(np.asarray(fz(R, TH), float), R.shape).astype(float)
        Z = np.where(np.isfinite(Z), Z, np.nan)
    return _render_surface3d(spec, X, Y, Z, "z = " + s, cmap,
                             bool(spec.get("colorbar", True)), fmt)


def build_spherical(spec):
    """Spherical surface r = f(theta, phi):
       x = r sinθ cosφ, y = r sinθ sinφ, z = r cosθ.
       θ polar ∈[0,π], φ azimuth ∈[0,2π]."""
    s = (spec.get("function3d") or "").strip()
    if not s:
        raise ValueError("Enter a radius r = f(theta, phi).")
    (thmin, thmax), (phmin, phmax) = _two_ranges(spec, (0.0, np.pi),
                                                 (0.0, 2 * np.pi))
    n = max(10, min(int(spec.get("samples", 80)), 200))
    cmap = spec.get("cmap", "viridis")
    fmt = (spec.get("format") or "png").lower()
    if fmt not in ("svg", "png"):
        raise ValueError("format must be 'svg' or 'png'.")

    expr = _parse(s, {_TH, _PHI})
    fr = sp.lambdify((_TH, _PHI), expr, modules=["numpy"])
    th = np.linspace(thmin, thmax, n)
    ph = np.linspace(phmin, phmax, n)
    TH, PH = np.meshgrid(th, ph)
    with np.errstate(all="ignore"):
        Rr = np.broadcast_to(np.asarray(fr(TH, PH), float), TH.shape).astype(float)
    X = Rr * np.sin(TH) * np.cos(PH)
    Y = Rr * np.sin(TH) * np.sin(PH)
    Z = Rr * np.cos(TH)
    for A in (X, Y, Z):
        A[~np.isfinite(A)] = np.nan
    return _render_surface3d(spec, X, Y, Z, "r = " + s, cmap,
                             bool(spec.get("colorbar", True)), fmt)


def build_param_surface(spec):
    """Parametric surface x(u,v), y(u,v), z(u,v).  Params: u, v.
    Enables tori, Möbius strips, minimal surfaces, etc."""
    xs_ = (spec.get("xfunc") or "").strip()
    ys_ = (spec.get("yfunc") or "").strip()
    zs_ = (spec.get("zfunc") or "").strip()
    if not (xs_ and ys_ and zs_):
        raise ValueError("Enter all three: x(u,v), y(u,v), z(u,v).")
    (umin, umax), (vmin, vmax) = _two_ranges(spec, (0.0, 2 * np.pi),
                                             (0.0, 2 * np.pi))
    n = max(10, min(int(spec.get("samples", 80)), 200))
    cmap = spec.get("cmap", "viridis")
    fmt = (spec.get("format") or "png").lower()
    if fmt not in ("svg", "png"):
        raise ValueError("format must be 'svg' or 'png'.")

    ex = _parse(xs_, {_U, _V})
    ey = _parse(ys_, {_U, _V})
    ez = _parse(zs_, {_U, _V})
    fx = sp.lambdify((_U, _V), ex, modules=["numpy"])
    fy = sp.lambdify((_U, _V), ey, modules=["numpy"])
    fz = sp.lambdify((_U, _V), ez, modules=["numpy"])
    uu = np.linspace(umin, umax, n)
    vv = np.linspace(vmin, vmax, n)
    U, V = np.meshgrid(uu, vv)
    with np.errstate(all="ignore"):
        X = np.broadcast_to(np.asarray(fx(U, V), float), U.shape).astype(float)
        Y = np.broadcast_to(np.asarray(fy(U, V), float), U.shape).astype(float)
        Z = np.broadcast_to(np.asarray(fz(U, V), float), U.shape).astype(float)
    for A in (X, Y, Z):
        A[~np.isfinite(A)] = np.nan
    return _render_surface3d(spec, X, Y, Z, "(x,y,z)(u,v)", cmap,
                             bool(spec.get("colorbar", True)), fmt)


# ==========================================================================
# 2D NEJEDNAKOSTI  (do dvije; ako su dvije, prikazuje se i presjek)
# ==========================================================================
_INEQ_RE = _re_compile = __import__("re").compile(
    r"^\s*(.+?)\s*(<=|>=|=<|=>|<|>)\s*(.+?)\s*$")


def _ineq_mask(s, Xg, Yg):
    """Parse 'lhs OP rhs' (svaka strana izraz u x i/ili y) → (bool maska, label).
    Dopušteni oblici: y < f(x), f(x) >= g(x), x^2+y^2 < 4, …"""
    m = _INEQ_RE.match(s)
    if not m:
        raise ValueError("Not an inequality (need <, >, <= or >=): %s" % s)
    lhs_s, op, rhs_s = m.group(1), m.group(2), m.group(3)
    op = op.replace("=<", "<=").replace("=>", ">=")
    lhs = _parse(lhs_s, {_X, _Y})
    rhs = _parse(rhs_s, {_X, _Y})
    fl = sp.lambdify((_X, _Y), lhs, modules=["numpy"])
    fr = sp.lambdify((_X, _Y), rhs, modules=["numpy"])
    with np.errstate(all="ignore"):
        L = np.broadcast_to(np.asarray(fl(Xg, Yg), float), Xg.shape).astype(float)
        R = np.broadcast_to(np.asarray(fr(Xg, Yg), float), Xg.shape).astype(float)
    D = L - R
    ok = np.isfinite(D)
    if op == "<":
        mask = ok & (D < 0)
    elif op == "<=":
        mask = ok & (D <= 0)
    elif op == ">":
        mask = ok & (D > 0)
    else:  # >=
        mask = ok & (D >= 0)
    closed = op in ("<=", ">=")   # granica uključena → puna crna krivulja
    return mask, s, D, closed


def _ineq_as_y(s):
    """Ako je nejednakost oblika 'y OP f(x)' ili 'f(x) OP y' (jedna strana je
    goli y), vrati (op, f_izraz) normalizirano na y OP f(x); inače None."""
    m = _INEQ_RE.match(s)
    if not m:
        return None
    lhs_s, op, rhs_s = m.group(1), m.group(2), m.group(3)
    op = op.replace("=<", "<=").replace("=>", ">=")
    lhs = _parse(lhs_s, {_X, _Y})
    rhs = _parse(rhs_s, {_X, _Y})
    if lhs == _Y and _Y not in rhs.free_symbols:
        return op, rhs                      # y OP f(x)
    if rhs == _Y and _Y not in lhs.free_symbols:
        flip = {"<": ">", "<=": ">=", ">": "<", ">=": "<="}[op]
        return flip, lhs                    # f(x) OP y  →  y FLIP f(x)
    return None


def _ineq_as_x(s):
    """Ako je nejednakost samo u x (bez y), vrati (op, g_izraz) gdje je
    g(x) OP 0; inače None."""
    m = _INEQ_RE.match(s)
    if not m:
        return None
    lhs_s, op, rhs_s = m.group(1), m.group(2), m.group(3)
    op = op.replace("=<", "<=").replace("=>", ">=")
    lhs = _parse(lhs_s, {_X, _Y})
    rhs = _parse(rhs_s, {_X, _Y})
    g = lhs - rhs
    if _Y in g.free_symbols:
        return None
    return op, g


def _fmt_num(v):
    """Lijep ispis granice intervala: egzaktno gdje je kratko (√2, π, razlomak),
    inače zaokruženo na 4 zn. mjesta."""
    try:
        v = sp.nsimplify(v, [sp.pi, sp.sqrt(2), sp.sqrt(3), sp.E],
                         rational=False)
    except Exception:
        pass
    s = sp.sstr(v)
    if len(s) > 10 or "." in s and s.replace(".", "").replace("-", "").isdigit():
        try:
            s = ("%.4g" % float(v))
        except Exception:
            pass
    s = s.replace("sqrt", "√").replace("pi", "π").replace("**", "^") \
         .replace("*", "").replace("oo", "∞")
    s = re.sub(r"√\(([^()]+)\)", r"√\1", s)   # √(2) → √2
    return s


def _fmt_interval(iv):
    """Jedan sympy Interval → '(a, b)' / '[a, b]' s lijepim granicama."""
    lo = _fmt_num(iv.start)
    hi = _fmt_num(iv.end)
    lb = "(" if iv.left_open else "["
    rb = ")" if iv.right_open else "]"
    return "%s%s, %s%s" % (lb, lo, hi, rb)


def _fmt_set(sol):
    """Sympy skup rješenja → čitljiv string intervala (ili unije), ili None."""
    try:
        if sol == sp.S.EmptySet:
            return "∅"
        if sol == sp.S.Reals:
            return "ℝ"
        if isinstance(sol, sp.Interval):
            return _fmt_interval(sol)
        if isinstance(sol, sp.Union):
            parts = [_fmt_interval(a) for a in sol.args
                     if isinstance(a, sp.Interval)]
            if len(parts) == len(sol.args):
                return " ∪ ".join(parts)
        return sp.sstr(sol)
    except Exception:
        return None


def _intersection_text(funcs):
    """Pokušaj izračunati interval presjeka za LAGANE slučajeve:
      - obje nejednakosti su 1D u x  → presjek skupova rješenja u x
      - obje su oblika y OP f(x)      → raspon x gdje je y-traka neprazna
    Vrati string 'x ∈ …' ili None ako se ne da lako/smisleno."""
    if len(funcs) != 2:
        return None
    # slučaj A: obje 1D u x
    xa, xb = _ineq_as_x(funcs[0]), _ineq_as_x(funcs[1])
    if xa and xb:
        try:
            rel = {"<": sp.StrictLessThan, "<=": sp.LessThan,
                   ">": sp.StrictGreaterThan, ">=": sp.GreaterThan}
            s1 = sp.solve_univariate_inequality(
                rel[xa[0]](xa[1], 0), _X, relational=False)
            s2 = sp.solve_univariate_inequality(
                rel[xb[0]](xb[1], 0), _X, relational=False)
            inter = s1.intersect(s2)
            t = _fmt_set(inter)
            return ("x ∈ " + t) if t else None
        except Exception:
            return None
    # slučaj B: obje y OP f(x) → presjek je traka; x-raspon gdje postoji
    ya, yb = _ineq_as_y(funcs[0]), _ineq_as_y(funcs[1])
    if ya and yb:
        lowers = [(op, f) for op, f in (ya, yb) if op in (">", ">=")]
        uppers = [(op, f) for op, f in (ya, yb) if op in ("<", "<=")]
        if not lowers or not uppers:
            return None  # obje gornje ili obje donje → traka neomeđena, preskoči
        try:
            up = sp.Min(*[f for _, f in uppers]) if len(uppers) > 1 \
                else uppers[0][1]
            lo = sp.Max(*[f for _, f in lowers]) if len(lowers) > 1 \
                else lowers[0][1]
            # rub x₀ (gdje up=lo) je UKLJUČEN samo ako SVE nejednakosti koje
            # omeđuju tu stranu dopuštaju jednakost (≤/≥) — tad točka y=up=lo
            # zadovoljava obje. Inače je rub otvoren.
            all_closed = all(op in ("<=", ">=") for op, _ in (ya, yb))
            rel = sp.GreaterThan if all_closed else sp.StrictGreaterThan
            sol = sp.solve_univariate_inequality(
                rel(up - lo, 0), _X, relational=False)
            t = _fmt_set(sol)
            return ("x ∈ " + t) if t else None
        except Exception:
            return None
    return None


def build_inequalities(spec):
    """Do dvije nejednakosti. Svaka se sjenča svijetlo svojom bojom; ako su
    dvije, presjek (gdje OBJE vrijede) se dodatno zasjenča zasićeno."""
    funcs = spec.get("functions") or []
    if isinstance(funcs, str):
        funcs = [funcs]
    funcs = [s for s in (f.strip() for f in funcs) if s][:2]
    if not funcs:
        raise ValueError("Enter at least one inequality, e.g. y < x^2-1.")

    xr = spec.get("xrange") or [-10.0, 10.0]
    xmin, xmax = float(xr[0]), float(xr[1])
    if not (xmax > xmin):
        raise ValueError("Invalid X range: xmax must be greater than xmin.")
    yr = spec.get("yrange")
    if yr and yr[0] is not None and yr[1] is not None:
        ymin, ymax = float(yr[0]), float(yr[1])
    else:
        ymin, ymax = xmin, xmax
    n = max(100, min(int(spec.get("samples", 500)), 1200))
    legend = bool(spec.get("legend", True))
    fmt = (spec.get("format") or "svg").lower()
    if fmt not in ("svg", "png"):
        raise ValueError("format must be 'svg' or 'png'.")

    fig, ax = plt.subplots(figsize=_figsize(spec))
    xs = np.linspace(xmin, xmax, n)
    ys = np.linspace(ymin, ymax, n)
    Xg, Yg = np.meshgrid(xs, ys)
    extent = (xmin, xmax, ymin, ymax)

    colors = ["#1f77b4", "#ff7f0e"]
    masks = []
    handles = []
    boundaries = []   # (D, closed) za crtanje granične krivulje poslije
    for i, s in enumerate(funcs):
        mask, label, D, closed = _ineq_mask(s, Xg, Yg)
        masks.append(mask)
        boundaries.append((D, closed))
        rgba = matplotlib.colors.to_rgb(colors[i])
        # svijetlo ispunjeno područje gdje ta nejednakost vrijedi
        layer = np.zeros(mask.shape + (4,), float)
        layer[..., 0], layer[..., 1], layer[..., 2] = rgba
        layer[..., 3] = np.where(mask, 0.22, 0.0)
        # shading BELOW the grid (negative zorder) so grid lines stay visible
        # through the filled region
        ax.imshow(layer, origin="lower", extent=extent, aspect="auto",
                  interpolation="nearest", zorder=-3 + i * 0.1)
        handles.append(matplotlib.patches.Patch(
            facecolor=colors[i], alpha=0.5, label=label))

    # granična krivulja jednakosti (L = R): puna crna ako je rub uključen
    # (≤ / ≥), isprekidana ako nije (< / >)
    for (D, closed) in boundaries:
        try:
            ax.contour(Xg, Yg, D, levels=[0.0], colors="black",
                       linewidths=1.1,
                       linestyles="solid" if closed else "dashed",
                       zorder=3)
        except Exception:
            pass

    # presjek zasićeno
    inter_text = None
    if len(masks) == 2:
        inter = masks[0] & masks[1]
        layer = np.zeros(inter.shape + (4,), float)
        rgba = matplotlib.colors.to_rgb("#2ca02c")
        layer[..., 0], layer[..., 1], layer[..., 2] = rgba
        layer[..., 3] = np.where(inter, 0.55, 0.0)
        ax.imshow(layer, origin="lower", extent=extent, aspect="auto",
                  interpolation="nearest", zorder=-2)
        # pokušaj egzaktni interval presjeka (samo lagani slučajevi)
        try:
            inter_text = _intersection_text(funcs)
        except Exception:
            inter_text = None
        lbl = "intersection"
        if inter_text:
            lbl = "intersection:  " + inter_text
        handles.append(matplotlib.patches.Patch(
            facecolor="#2ca02c", alpha=0.75, label=lbl))

    ax.set_xlim(xmin, xmax)
    ax.set_ylim(ymin, ymax)
    core2d(ax, spec)
    if legend and handles:
        if inter_text:
            # interval zna biti dug → legenda ISPOD plota (više horizontalnog
            # prostora, ne steže širinu grafa)
            ax.legend(handles=handles, loc="upper center",
                      bbox_to_anchor=(0.5, -0.12), fontsize="small",
                      framealpha=0.9, ncol=1, borderaxespad=0.0)
        else:
            # pojedinačne nejednakosti (bez intervala) → normalno, unutra
            ax.legend(handles=handles, loc="best", fontsize="small")
    fig.tight_layout()
    path = _save(fig, spec, fmt)
    return {"ok": True, "path": path, "format": fmt, "n": len(funcs)}


# ==========================================================================
# DERIVACIJE  (osnovna f + uzastopne derivacije; stop kad postane 0)
# ==========================================================================
def build_derivative(spec):
    """Nacrta f(x) i njezine uzastopne derivacije do reda 'nderiv'.
    Staje ranije ako derivacija postane identički 0. Legenda = eksplicitni
    (pojednostavljeni) izraz svake krivulje."""
    funcs = spec.get("functions") or []
    if isinstance(funcs, str):
        funcs = [funcs]
    funcs = [s for s in (f.strip() for f in funcs) if s]
    if not funcs:
        raise ValueError("Enter a function f(x), e.g. x^3-3x.")
    base = funcs[0]
    nderiv = max(0, min(int(spec.get("nderiv", 1) or 0), 8))

    xr = spec.get("xrange") or [-10.0, 10.0]
    xmin, xmax = float(xr[0]), float(xr[1])
    if not (xmax > xmin):
        raise ValueError("Invalid X range: xmax must be greater than xmin.")
    yr = spec.get("yrange")
    samples = max(50, min(int(spec.get("samples", 800)), 20000))
    legend = bool(spec.get("legend", True))
    fmt = (spec.get("format") or "svg").lower()
    if fmt not in ("svg", "png"):
        raise ValueError("format must be 'svg' or 'png'.")

    fig, ax = plt.subplots(figsize=_figsize(spec))
    xs = np.linspace(xmin, xmax, samples)

    expr = _parse(base, {_X})
    exprs = [sp.simplify(expr)]
    for k in range(1, nderiv + 1):
        d = sp.simplify(sp.diff(expr, _X, k))
        exprs.append(d)
        if d == 0:          # daljnje derivacije su sve 0 → stani
            break

    n_ok = 0
    for i, e in enumerate(exprs):
        f = sp.lambdify(_X, e, modules=["numpy"])
        with np.errstate(all="ignore"):
            ys = np.asarray(f(xs) * np.ones_like(xs), dtype=float)
            ys = np.where(np.isfinite(ys), ys, np.nan)
        ys = _break_asymptotes(xs, ys)
        # legenda: eksplicitni izraz (f(x): baza, zatim derivacije)
        label = sp.sstr(e)
        if i == 0:
            label = "f(x) = " + label
        else:
            prime = "'" * i if i <= 3 else "^(%d)" % i
            label = ("f%s(x) = " % prime) + label
        ax.plot(xs, ys, label=label, linewidth=1.6)
        n_ok += 1

    ax.set_xlim(xmin, xmax)
    if yr:
        ax.set_ylim(float(yr[0]), float(yr[1]))
    core2d(ax, spec)
    if legend and n_ok:
        ax.legend(loc="best", fontsize="small")
    fig.tight_layout()
    path = _save(fig, spec, fmt)
    return {"ok": True, "path": path, "format": fmt, "n": n_ok}


# ==========================================================================
# ODREĐENI INTEGRAL  na [a, b]  (Riemann L/M/R + Simpson + egzaktno)
# ==========================================================================
def _riemann(fv, a, b, n, kind):
    """Riemannova suma. kind: 'left' | 'mid' | 'right'."""
    h = (b - a) / n
    if kind == "left":
        xs = a + h * np.arange(n)
    elif kind == "right":
        xs = a + h * np.arange(1, n + 1)
    else:  # mid
        xs = a + h * (np.arange(n) + 0.5)
    return float(np.sum(fv(xs)) * h)


def _simpson(fv, a, b, n):
    """Simpsonovo pravilo (n mora biti paran; podesi se)."""
    if n % 2 == 1:
        n += 1
    xs = np.linspace(a, b, n + 1)
    ys = fv(xs)
    h = (b - a) / n
    return float(h / 3.0 * (ys[0] + ys[-1]
                            + 4.0 * np.sum(ys[1:-1:2])
                            + 2.0 * np.sum(ys[2:-1:2])))


def build_integral(spec):
    """Određeni integral f(x) na [a, b]: krivulja + ispunjeno područje, a u
    legendi aproksimacije (Riemann L/M/R, Simpson) s vrijednošću i |greškom|
    naspram egzaktne vrijednosti (ako je sympy uspije izračunati)."""
    funcs = spec.get("functions") or []
    if isinstance(funcs, str):
        funcs = [funcs]
    funcs = [s for s in (f.strip() for f in funcs) if s]
    if not funcs:
        raise ValueError("Enter a function f(x), e.g. sin(x).")
    base = funcs[0]

    ab = spec.get("ab") or spec.get("interval")
    if not (ab and ab[0] is not None and ab[1] is not None):
        raise ValueError("Enter the interval limits a and b.")
    a, b = float(ab[0]), float(ab[1])
    if not (b > a):
        raise ValueError("Interval invalid: b must be greater than a.")
    nsub = max(1, min(int(spec.get("nsub", 10) or 10), 500))

    xr = spec.get("xrange")
    if xr and xr[0] is not None and xr[1] is not None:
        xmin, xmax = float(xr[0]), float(xr[1])
    else:
        pad = 0.15 * (b - a)
        xmin, xmax = a - pad, b + pad
    yr = spec.get("yrange")
    samples = max(50, min(int(spec.get("samples", 800)), 20000))
    legend = bool(spec.get("legend", True))
    fmt = (spec.get("format") or "svg").lower()
    if fmt not in ("svg", "png"):
        raise ValueError("format must be 'svg' or 'png'.")

    expr = _parse(base, {_X})
    fv = sp.lambdify(_X, expr, modules=["numpy"])

    # egzaktna vrijednost (ako uspije)
    exact = None
    try:
        val = sp.integrate(expr, (_X, sp.nsimplify(a), sp.nsimplify(b)))
        ev = complex(sp.N(val))
        if abs(ev.imag) < 1e-9 and sp.im(val) == 0:
            exact = float(ev.real)
    except Exception:
        exact = None

    def _fnum(xv):
        with np.errstate(all="ignore"):
            return np.asarray(fv(xv) * np.ones_like(xv), float)

    # koje metode korisnik želi u legendi (default: sve)
    methods = spec.get("methods")
    if not methods:
        methods = ["left", "mid", "right", "simpson"]
    _MNAME = {"left": "Riemann L", "mid": "Riemann M",
              "right": "Riemann R", "simpson": "Simpson"}
    approx = {}
    for mk in ("left", "mid", "right"):
        if mk in methods:
            approx[_MNAME[mk]] = _riemann(_fnum, a, b, nsub, mk)
    if "simpson" in methods:
        approx[_MNAME["simpson"]] = _simpson(_fnum, a, b, nsub)

    fig, ax = plt.subplots(figsize=_figsize(spec))
    xs = np.linspace(xmin, xmax, samples)
    with np.errstate(all="ignore"):
        ys = np.asarray(_fnum(xs), float)
        ys = np.where(np.isfinite(ys), ys, np.nan)
    ys = _break_asymptotes(xs, ys)
    flabel = "f(x) = " + sp.sstr(expr)
    ax.plot(xs, ys, color="#1f77b4", linewidth=1.8, label=flabel)

    # ispunjeno područje ispod krivulje na [a,b]
    xf = np.linspace(a, b, max(100, samples // 2))
    with np.errstate(all="ignore"):
        yf = np.asarray(_fnum(xf), float)
    # fill ISPOD grida (negativni zorder) da grid linije ostanu vidljive
    ax.fill_between(xf, 0, yf, where=np.isfinite(yf), alpha=0.18,
                    color="#1f77b4", zorder=-2)
    ax.axvline(a, color="#555", linewidth=0.8, linestyle="--")
    ax.axvline(b, color="#555", linewidth=0.8, linestyle="--")

    ax.set_xlim(xmin, xmax)
    if yr:
        ax.set_ylim(float(yr[0]), float(yr[1]))
    core2d(ax, spec)

    # legenda s obračunima (samo odabrane metode)
    handles = [matplotlib.lines.Line2D([], [], color="#1f77b4", linewidth=1.8,
                                       label=flabel)]
    if exact is not None:
        handles.append(matplotlib.patches.Patch(
            facecolor="none", edgecolor="none",
            label="exact = %.6g" % exact))
    for name in ("Riemann L", "Riemann M", "Riemann R", "Simpson"):
        if name not in approx:
            continue
        v = approx[name]
        if exact is not None:
            txt = "%s = %.6g  (err %.2g)" % (name, v, abs(v - exact))
        else:
            txt = "%s = %.6g" % (name, v)
        handles.append(matplotlib.patches.Patch(
            facecolor="none", edgecolor="none", label=txt))

    if legend:
        ax.legend(handles=handles, loc="best", fontsize="small",
                  handlelength=1.2)
    fig.tight_layout()
    path = _save(fig, spec, fmt)
    rep = {"ok": True, "path": path, "format": fmt, "n": 1,
           "approx": approx}
    if exact is not None:
        rep["exact"] = exact
    return rep


# ==========================================================================
# FIT (podaci + prilagodba krivulje)
# ==========================================================================
def _one_number(tok):
    """Pretvori jedan token u float. HR decimalni zarez → točka. Vrati None
    ako token nije broj. (Separatori su već maknuti prije ovoga.)"""
    t = tok.strip().replace("−", "-")  # unicode minus
    if not t:
        return None
    # ako ima JEDAN zarez i nema točke → zarez je decimala (HR); inače makni
    # zareze (bili bi separator tisućica, ali ovdje su rijetki)
    if t.count(",") == 1 and "." not in t:
        t = t.replace(",", ".")
    else:
        t = t.replace(",", "")
    try:
        return float(t)
    except ValueError:
        return None


def _split_line(line, sep):
    """Podijeli redak zadanim separatorom; za 'ws' po bilo kojem bijelom
    prostoru. Vrati listu ne-praznih tokena."""
    if sep == "ws":
        parts = re.split(r"\s+", line.strip())
    else:
        parts = line.split(sep)
    return [p for p in parts if p.strip() != ""]


def _parse_points(text):
    """Parsiraj multiline tekst (ili CSV sadržaj) u listu (x, y) parova.
    BLOCK-VOTING: isprobaj više strategija separatora na CIJELOM bloku i uzmi
    onu koja daje najviše redaka s TOČNO 2 broja. Decimalni zarez (HR) se
    podržava jer separator nikad nije zarez u strategijama B/C/ws."""
    # očisti: makni komentare (#), prazne retke, mogući BOM
    raw = text.replace("﻿", "")
    lines = []
    for ln in raw.splitlines():
        ln = ln.split("#", 1)[0].strip()
        if ln:
            lines.append(ln)
    if not lines:
        return []

    # strategije separatora (decimalni ZAREZ se tolerira jer separator ≠ zarez,
    # osim u strategiji "comma" gdje je zarez separator a decimala točka)
    strategies = ["tab", ";", "ws", ","]
    best, best_score = None, -1
    for sep in strategies:
        pts, ok = [], 0
        for ln in lines:
            toks = _split_line(ln, "ws" if sep == "ws" else sep)
            if len(toks) != 2:
                pts.append(None)
                continue
            if sep == ",":
                # zarez je separator → decimale moraju biti točka
                a = _one_number(toks[0].replace(",", ""))
                b = _one_number(toks[1].replace(",", ""))
            else:
                a = _one_number(toks[0])
                b = _one_number(toks[1])
            if a is not None and b is not None:
                pts.append((a, b)); ok += 1
            else:
                pts.append(None)
        if ok > best_score:
            best_score, best = ok, pts
    pairs = [p for p in (best or []) if p is not None]
    return pairs


# fit modeli: ime → (funkcija(x, *params), broj_param, latex-ish ispis)
def _fit_models():
    def f_exp(x, a, b, c):
        return a * np.exp(b * x) + c

    def f_log(x, a, b):
        return a * np.log(x) + b

    def f_pow(x, a, b):
        return a * np.power(x, b)

    def f_gauss(x, a, mu, sig, c):
        return a * np.exp(-((x - mu) ** 2) / (2.0 * sig ** 2)) + c
    return {
        "exp": (f_exp, 3),
        "log": (f_log, 2),
        "power": (f_pow, 2),
        "gaussian": (f_gauss, 4),
    }


def _fmt_coef(v):
    return ("%.4g" % v)


def _join_terms(terms):
    """Spoji (koef, 'x^k') članove u 'a·x^2 − b·x + c' s pravim predznacima."""
    out = ""
    for i, (v, suffix) in enumerate(terms):
        sign = "−" if v < 0 else "+"
        mag = _fmt_coef(abs(v))
        piece = (mag + suffix) if suffix else mag
        if i == 0:
            out = ("−" + piece) if v < 0 else piece
        else:
            out += " %s %s" % (sign, piece)
    return out


def _fit_equation(model, p, deg=None):
    """Čitljiva jednadžba fita iz parametara."""
    c = [_fmt_coef(v) for v in p]
    if model == "linear":
        return "y = " + _join_terms([(p[0], "·x"), (p[1], "")])
    if model == "polynomial":
        # p su koeficijenti najvišeg stupnja prvo (numpy.polyfit)
        n = len(p) - 1
        terms = []
        for i, v in enumerate(p):
            power = n - i
            suffix = "" if power == 0 else ("·x" if power == 1 else "·x^%d" % power)
            terms.append((v, suffix))
        return "y = " + _join_terms(terms)
    def signed(v):  # ' + 0.2' / ' − 0.2'
        return (" − " if v < 0 else " + ") + _fmt_coef(abs(v))
    if model == "exp":
        return "y = %s·e^(%s·x)%s" % (c[0], c[1], signed(p[2]))
    if model == "log":
        return "y = " + _join_terms([(p[0], "·ln(x)"), (p[1], "")])
    if model == "power":
        return "y = %s·x^%s" % (c[0], c[1])
    if model == "gaussian":
        return "y = %s·exp(−(x−%s)²/(2·%s²))%s" % (
            c[0], c[1], c[2], signed(p[3]))
    return "y = f(x)"


def _fit_p0(model, xs, ys):
    """Data-driven initial guesses for the non-linear models so curve_fit
    converges from the right basin (direction and asymptote taken from the
    points, not a fixed [1,1,1])."""
    xspan = (np.ptp(xs) or 1.0)
    yspan = (np.ptp(ys) or 1.0)
    rising = ys[-1] >= ys[0]
    if model == "exp":
        # a·e^(b·x) + c : c is the asymptote the tail approaches (≈ data min for
        # a monotone decay/growth that saturates)
        c0 = ys.min()
        a0 = ys[0] - c0
        if a0 == 0:
            a0 = yspan or 1.0
        ratio = (ys[-1] - c0) / a0
        if ratio > 0:
            b0 = np.log(ratio) / xspan
        else:
            b0 = (1.0 if rising else -1.0) / xspan
        return [a0, b0, c0]
    if model == "power":
        # a·x^b : log–log slope gives b, intercept gives a
        try:
            b0, la = np.polyfit(np.log(xs), np.log(np.abs(ys) + 1e-9), 1)
            a0 = np.exp(la)
            return [a0, b0]
        except Exception:
            return [1.0, 1.0]
    if model == "gaussian":
        # a·exp(−(x−μ)²/(2σ²)) + d : peak at the extreme y, width ~ quarter span
        d0 = ys.min()
        ipk = int(np.argmax(np.abs(ys - d0)))
        a0 = ys[ipk] - d0
        mu0 = xs[ipk]
        sig0 = xspan / 4.0 or 1.0
        return [a0, mu0, sig0, d0]
    if model == "log":
        # a·ln(x) + b : linear in ln(x)
        try:
            a0, b0 = np.polyfit(np.log(xs), ys, 1)
            return [a0, b0]
        except Exception:
            return [1.0, 1.0]
    return None


def _fit_one(model, xs, ys, deg=2):
    """Fit a single model to (xs, ys). Returns a dict with the fitted sampler,
    the readable equation, R², adjusted R² and the parameter count — or None if
    the model can't be fitted to this data (e.g. log on x ≤ 0, no convergence)."""
    from scipy.optimize import curve_fit
    try:
        if model == "linear":
            p = np.polyfit(xs, ys, 1)
            sampler = lambda x, _p=p: np.polyval(_p, x)
            eqn = _fit_equation("linear", p)
            k = 2
        elif model == "polynomial":
            d = max(1, min(int(deg), 10))
            if len(xs) <= d:
                return None
            p = np.polyfit(xs, ys, d)
            sampler = lambda x, _p=p: np.polyval(_p, x)
            eqn = _fit_equation("polynomial", p)
            k = d + 1
        else:
            models = _fit_models()
            if model not in models:
                return None
            func, k = models[model]
            if model in ("log", "power") and np.any(xs <= 0):
                return None
            p0 = _fit_p0(model, xs, ys)
            import warnings
            with warnings.catch_warnings():
                # a perfect fit gives zero residual → covariance can't be
                # estimated; harmless, so keep the console clean
                warnings.simplefilter("ignore")
                p, _ = curve_fit(func, xs, ys, p0=p0, maxfev=20000)
            sampler = lambda x, _f=func, _p=p: _f(x, *_p)
            eqn = _fit_equation(model, p)
    except Exception:
        return None

    yhat = sampler(xs)
    if not np.all(np.isfinite(yhat)):
        return None
    # sanity: reject a fit whose shape parameters wander far outside the data
    # (e.g. a "gaussian" with its peak at x = −36 mimicking an exponential —
    # a great R² for a meaningless model). Guards against false perfectionism.
    xlo, xhi = float(np.min(xs)), float(np.max(xs))
    xspan = (xhi - xlo) or 1.0
    if model == "gaussian":
        mu = p[1]
        if not (xlo - xspan <= mu <= xhi + xspan):
            return None
    elif model == "exp":
        # a near-zero rate on a wide-amplitude term is just a disguised line
        if abs(p[1]) < 1e-6 and abs(p[0]) > 10.0 * (abs(np.ptp(ys)) or 1.0):
            return None
    ss_res = float(np.sum((ys - yhat) ** 2))
    ss_tot = float(np.sum((ys - np.mean(ys)) ** 2))
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 1.0
    # adjusted R² penalises parameter count so a wiggly high-degree polynomial
    # doesn't win just by threading every point
    n = len(xs)
    if n - k - 1 > 0 and ss_tot > 0:
        adj = 1.0 - (1.0 - r2) * (n - 1.0) / (n - k - 1.0)
    else:
        adj = r2
    return {"model": model, "sampler": sampler, "eqn": eqn,
            "r2": r2, "adj": adj, "k": k}


def _best_fit(xs, ys):
    """Try the standard models and return the most trustworthy one. Models are
    ranked from simple to complex; a more complex model only wins if its
    adjusted R² is clearly better (parsimony), so a wiggly high-degree
    polynomial doesn't beat a clean exp by a rounding error."""
    # (model, degree, complexity rank) — lower rank = simpler/preferred on ties
    plan = [("linear", None, 1), ("exp", None, 2), ("log", None, 2),
            ("power", None, 2), ("polynomial", 2, 3), ("gaussian", None, 3),
            ("polynomial", 3, 4)]
    MARGIN = 0.01   # a step up in complexity must buy at least this much adj R²
    best = None
    for mdl, d, rank in plan:
        res = _fit_one(mdl, xs, ys, deg=(d or 2))
        if res is None:
            continue
        res["rank"] = rank
        if mdl == "polynomial":
            res["model"] = "poly%d" % d
        if best is None:
            best = res
            continue
        if res["rank"] <= best["rank"]:
            # same or simpler: win on any improvement
            if res["adj"] > best["adj"]:
                best = res
        else:
            # more complex: must clear the parsimony margin
            if res["adj"] > best["adj"] + MARGIN:
                best = res
    return best


def build_fit(spec):
    """Prilagodba krivulje točkama (scatter + fit). Modeli: linear, polynomial
    (stupanj), exp, log, power, gaussian. Legenda: jednadžba fita + R².
    Kvačica 'compare' doda i automatski najbolji model (po adjusted R²)."""
    # scipy is imported lazily inside _fit_one (only the non-linear models need
    # it); linear/polynomial fits work with numpy alone.

    # točke: ili već parsirane u spec['points'], ili sirovi tekst
    pts = spec.get("points")
    if not pts:
        pts = _parse_points(spec.get("data", "") or "")
    pts = [(float(a), float(b)) for a, b in pts]
    if len(pts) < 2:
        raise ValueError("Enter at least 2 data points (x y per line).")
    xs = np.array([p[0] for p in pts], float)
    ys = np.array([p[1] for p in pts], float)
    order = np.argsort(xs)
    xs, ys = xs[order], ys[order]

    model = (spec.get("model") or "linear").lower()
    deg = int(spec.get("degree", 2) or 2)
    legend = bool(spec.get("legend", True))
    fmt = (spec.get("format") or "svg").lower()
    if fmt not in ("svg", "png"):
        raise ValueError("format must be 'svg' or 'png'.")

    # fit
    # user's chosen model — the primary fit; errors here are reported (unlike
    # the silent skips inside the best-fit search)
    if model not in ("linear", "polynomial"):
        try:
            import scipy.optimize  # noqa: F401
        except Exception:
            raise ValueError(
                "The %s fit needs SciPy. Install it in the system Python "
                "(e.g. 'pip install scipy' or the python3-scipy package), or "
                "use the linear/polynomial fit, which need only NumPy." % model)
    if model in ("log", "power") and np.any(xs <= 0):
        raise ValueError("%s fit needs x > 0 for all points." % model)
    main = _fit_one(model, xs, ys, deg=deg)
    if main is None:
        raise ValueError("Couldn't fit a %s model to this data." % model)
    r2 = main["r2"]
    eqn = main["eqn"]

    xg = np.linspace(xs.min(), xs.max(), 400)

    fig, ax = plt.subplots(figsize=_figsize(spec))
    ax.scatter(xs, ys, s=28, color="#1f77b4", zorder=3, label="data (%d pts)"
               % len(xs))
    ax.plot(xg, main["sampler"](xg), color="#d62728", linewidth=1.8, zorder=2,
            label="%s   (R² = %.4f)" % (eqn, r2))

    # optional: overlay the complexity-penalised best fit so the user can judge
    # whether it beats their own idea — their model stays the primary curve
    best_info = None
    if bool(spec.get("compare")):
        best = _best_fit(xs, ys)
        if best is not None:
            same = (best["model"] == model) or (
                abs(best["r2"] - r2) < 1e-4 and best["k"] >= main["k"])
            best_info = {"model": best["model"], "r2": best["r2"],
                         "equation": best["eqn"], "same_as_chosen": bool(same)}
            if not same:
                ax.plot(xg, best["sampler"](xg), color="#2ca02c",
                        linewidth=1.4, linestyle="--", zorder=1,
                        label="best: %s = %s   (R² = %.4f)"
                        % (best["model"], best["eqn"], best["r2"]))

    xr = spec.get("xrange")
    yr = spec.get("yrange")
    if xr and xr[0] is not None and xr[1] is not None:
        ax.set_xlim(float(xr[0]), float(xr[1]))
    if yr and yr[0] is not None and yr[1] is not None:
        ax.set_ylim(float(yr[0]), float(yr[1]))
    core2d(ax, spec)
    if legend:
        ax.legend(loc="best", fontsize="small")
    fig.tight_layout()
    path = _save(fig, spec, fmt)
    out = {"ok": True, "path": path, "format": fmt, "n": len(xs),
           "model": model, "r2": r2, "equation": eqn}
    if best_info is not None:
        out["best"] = best_info
    return out


# ==========================================================================
# DISPATCHER
# ==========================================================================
_BUILDERS = {
    "2d": build_2d,
    "fit": build_fit,
    "parametric": build_parametric,
    "polar": build_polar,
    "implicit": build_implicit,
    "inequalities": build_inequalities,
    "derivative": build_derivative,
    "integral": build_integral,
    "3d": build_3d,
    "cylindrical": build_cylindrical,
    "spherical": build_spherical,
    "param_surface": build_param_surface,
}


def build(spec):
    if not HAVE_SYMPY:
        raise RuntimeError("sympy is required but not available")
    kind = (spec.get("kind") or "2d").lower()
    builder = _BUILDERS.get(kind)
    if builder is None:
        raise ValueError("Unknown plot kind: %s" % kind)
    return builder(spec)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Plot builder (symplot core + matplotlib)")
    ap.add_argument("--spec", help="JSON spec file (instead of stdin)")
    args = ap.parse_args(argv)
    try:
        if args.spec:
            with open(args.spec, "r", encoding="utf-8") as fh:
                spec = json.load(fh)
        else:
            spec = json.load(sys.stdin)
        result = build(spec)
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
