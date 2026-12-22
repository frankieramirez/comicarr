#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Comicarr is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Comicarr.  If not, see <http://www.gnu.org/licenses/>.

"""Tests for scripts/check_mono_utilities.py — type sizes only move toward DESIGN.md."""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_mono_utilities.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_mono_utilities", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _with_source(guard, monkeypatch, tmp_path, classes):
    src = tmp_path / "frontend" / "src"
    src.mkdir(parents=True)
    (src / "Box.tsx").write_text('export const c = "%s";\n' % classes, encoding="utf-8")
    monkeypatch.setattr(guard, "ROOT", tmp_path)
    monkeypatch.setattr(guard, "SRC", src)
    monkeypatch.setattr(guard, "MAX_TEN_PX_UPPERCASE", 0)


@pytest.mark.parametrize(
    "classes, allowed, message",
    [
        ("text-[11px] text-[13px] text-[15px] text-xs", 0, None),
        ("md:text-[28px] text-[12px]", 2, None),
        ("md:text-[28px] text-[12px]", 1, "rose to 2"),
        ("md:text-[28px] text-[12px]", 3, "fell to 2"),
        ("text-[12.5px]", 1, "fraction of a pixel"),
    ],
)
def test_sizes_off_the_steps_only_shrink(tmp_path, monkeypatch, capsys, classes, allowed, message):
    guard = _load()
    _with_source(guard, monkeypatch, tmp_path, classes)
    monkeypatch.setattr(guard, "MAX_OFF_STEP_SIZES", allowed)

    assert guard.main() == (1 if message else 0)
    assert (message or "") in capsys.readouterr().err


def test_real_tree_passes():
    guard = _load()
    assert guard.main() == 0


def test_exact_label_duplicate_is_rejected(tmp_path, monkeypatch, capsys):
    guard = _load()
    src = tmp_path / "frontend" / "src"
    src.mkdir(parents=True)
    (src / "Box.tsx").write_text(
        'export const c = "font-mono text-[10px] uppercase tracking-[0.08em] text-muted-foreground";\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(guard, "ROOT", tmp_path)
    monkeypatch.setattr(guard, "SRC", src)
    monkeypatch.setattr(guard, "MAX_TEN_PX_UPPERCASE", 1)
    monkeypatch.setattr(guard, "MAX_OFF_STEP_SIZES", 1)
    assert guard.main() == 1
    err = capsys.readouterr().err
    assert "mono-label" in err


def test_exact_meta_duplicate_is_rejected(tmp_path, monkeypatch, capsys):
    guard = _load()
    src = tmp_path / "frontend" / "src"
    src.mkdir(parents=True)
    (src / "Box.tsx").write_text(
        'export const c = "ml-auto font-mono text-[11px] text-muted-foreground";\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(guard, "ROOT", tmp_path)
    monkeypatch.setattr(guard, "SRC", src)
    monkeypatch.setattr(guard, "MAX_TEN_PX_UPPERCASE", 0)
    assert guard.main() == 1
    err = capsys.readouterr().err
    assert "mono-meta" in err


def test_opacity_muted_is_not_an_exact_meta(tmp_path, monkeypatch):
    guard = _load()
    src = tmp_path / "frontend" / "src"
    src.mkdir(parents=True)
    (src / "Box.tsx").write_text(
        'export const c = "font-mono text-[11px] text-muted-foreground/70";\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(guard, "MAX_OFF_STEP_SIZES", 0)
    monkeypatch.setattr(guard, "ROOT", tmp_path)
    monkeypatch.setattr(guard, "SRC", src)
    monkeypatch.setattr(guard, "MAX_TEN_PX_UPPERCASE", 0)
    assert guard.main() == 0


def test_other_tracking_is_counted_not_exact_label(tmp_path, monkeypatch, capsys):
    guard = _load()
    src = tmp_path / "frontend" / "src"
    src.mkdir(parents=True)
    (src / "Box.tsx").write_text(
        'export const c = "font-mono text-[10px] uppercase tracking-wider text-muted-foreground";\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(guard, "ROOT", tmp_path)
    monkeypatch.setattr(guard, "SRC", src)
    monkeypatch.setattr(guard, "MAX_TEN_PX_UPPERCASE", 0)
    assert guard.main() == 1
    err = capsys.readouterr().err
    assert "text-[10px] uppercase" in err
    assert "exact .mono-label" not in err
