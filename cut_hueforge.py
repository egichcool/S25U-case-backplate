#!/usr/bin/env python3
"""
Автоматическая обрезка любого HueForge STL под чехол Samsung Galaxy S25 Ultra
(профиль MakerWorld #3609838: Wave_Backplate_Case.stl).

Особенности:
- НЕ масштабирует ось Z (Scale Z = 100%), сохраняя оптическую толщину слоёв (TD) HueForge.
- Автоматически формирует точный замковый бортик чехла (Z = 0..1.60 мм, фаска 0.35 мм × 45°)
  и вырез под блок камер S25 Ultra.
- Автоматически поднимает HueForge по Z кратно слою 0.08 мм так, чтобы все смены цвета
  были выше замкового бортика (1.60 мм), и пересчитывает расписание смены филамента (Swap Instructions).
- Использует быстрый C++ булев движок manifold3d + резервный 2.5D-реконструктор для «битых» STL.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import manifold3d as m3d
import numpy as np
import trimesh


BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"

PHONE_PROFILES = {
    "s25u": {
        "name": "Samsung Galaxy S25 Ultra",
        "contours": TEMPLATES_DIR / "s25u_contours.json",
        "flange_stl": TEMPLATES_DIR / "internal_flange_1.60mm.stl",
        "suffix": "S25Ultra_Case",
    },
    "a57": {
        "name": "Samsung Galaxy A57 5G",
        "contours": TEMPLATES_DIR / "a57" / "a57_contours.json",
        "flange_stl": TEMPLATES_DIR / "a57" / "internal_flange_1.60mm.stl",
        "suffix": "A57_Case",
    },
    "a32_4g": {
        "name": "Samsung Galaxy A32 4G",
        "contours": TEMPLATES_DIR / "a32_4g" / "a32_4g_contours.json",
        "flange_stl": TEMPLATES_DIR / "a32_4g" / "internal_flange_1.60mm.stl",
        "suffix": "A32_4G_Case",
    },
}
CONTOURS_PATH = PHONE_PROFILES["s25u"]["contours"]
FLANGE_STL_PATH = PHONE_PROFILES["s25u"]["flange_stl"]


@dataclass
class CutReport:
    phone_id: str
    input_size_mm: Tuple[float, float, float]
    detected_base_z_mm: float
    applied_scale_xy: float
    applied_rotate_deg: float
    applied_mirror_x: bool
    applied_offset_xy_mm: Tuple[float, float]
    delta_z_mm: float
    delta_layers: int
    effective_base_z_mm: float
    output_size_mm: Tuple[float, float, float]
    output_triangles: int
    is_watertight: bool
    used_fallback_25d: bool
    elapsed_sec: float
    translated_swaps: List[str]


def load_template_assets(phone: str = "s25u"):
    if phone not in PHONE_PROFILES:
        raise ValueError(f"Unknown phone profile '{phone}'. Choose from: {list(PHONE_PROFILES)}")
    prof = PHONE_PROFILES[phone]
    with open(prof["contours"], "r", encoding="utf-8") as fp:
        contours = json.load(fp)
    raw_flange = trimesh.load(str(prof["flange_stl"]), process=False)
    v32 = raw_flange.vertices.astype(np.float32)
    uniq_v, inv = np.unique(v32, axis=0, return_inverse=True)
    f32 = inv[raw_flange.faces].astype(np.uint32)
    man_flange = m3d.Manifold(m3d.Mesh(vert_properties=uniq_v, tri_verts=f32))
    if man_flange.status() != m3d.Error.NoError:
        raise RuntimeError(f"Template flange manifold error: {man_flange.status()}")
    return contours, man_flange


def detect_hueforge_base_z(verts: np.ndarray, faces: np.ndarray) -> float:
    """
    Определяет толщину базовой подложки (Min Depth) исходного HueForge STL.
    Ищет минимальную высоту Z среди верхних горизонтальных/рельефных граней (nz > 0.2).
    """
    v0 = verts[faces[:, 0]]
    v1 = verts[faces[:, 1]]
    v2 = verts[faces[:, 2]]
    cross = np.cross(v1 - v0, v2 - v0)
    areas = 0.5 * np.linalg.norm(cross, axis=1)
    valid = areas > 1e-7
    if not np.any(valid):
        return 0.64
    nz = cross[valid, 2] / (2.0 * areas[valid])
    z_centers = (v0[valid, 2] + v1[valid, 2] + v2[valid, 2]) / 3.0
    top_mask = (nz > 0.25) & (z_centers > 0.04)
    if not np.any(top_mask):
        return 0.64
    top_z = z_centers[top_mask]
    top_areas = areas[valid][top_mask]
    # Взвешенный по площади 2-й перцентиль высоты верхних граней = базовая подложка HueForge
    order = np.argsort(top_z)
    cum_area = np.cumsum(top_areas[order])
    idx = np.searchsorted(cum_area, 0.02 * cum_area[-1])
    idx = min(idx, len(order) - 1)
    est = float(top_z[order[idx]])
    # Округляем до 0.04 мм
    return round(round(est / 0.04) * 0.04, 3)


def z_to_layer_num(z_mm: float, first_layer_h: float = 0.16, layer_h: float = 0.08) -> int:
    if z_mm <= first_layer_h + 1e-6:
        return 1
    return 1 + int(round((z_mm - first_layer_h) / layer_h))


def translate_swap_instructions(
    swap_text: str,
    delta_z_mm: float,
    first_layer_h: float = 0.16,
    layer_h: float = 0.08,
) -> List[str]:
    """
    Автоматически пересчитывает стандартный текст HueForge Swap Instructions
    с учётом сдвига подложки +delta_z_mm.
    """
    if not swap_text or not swap_text.strip():
        return []

    delta_layers = int(round(delta_z_mm / layer_h))
    out_lines: List[str] = []

    for line in swap_text.strip().splitlines():
        s = line.strip()
        if not s:
            continue

        # Ищем паттерны вида "layer #8 (0.72mm)" или "Layer 23 (1.92 mm)" или "на слое 12 (1.04 мм)"
        def repl_layer_and_mm(match: re.Match) -> str:
            prefix = match.group(1)
            old_layer = int(match.group(2))
            mid = match.group(3)
            old_mm = float(match.group(4).replace(",", "."))
            unit = match.group(5)
            new_mm = round(old_mm + delta_z_mm, 2)
            new_layer = z_to_layer_num(new_mm, first_layer_h, layer_h)
            return f"{prefix}{new_layer}{mid}{new_mm:.2f}{unit}"

        pattern = re.compile(
            r"((?:layer|сло[ейя])\s*#?\s*)(\d+)(\s*\(\s*)(\d+(?:[.,]\d+)?)(\s*(?:mm|мм)\s*\))",
            re.IGNORECASE,
        )
        if pattern.search(s):
            out_lines.append(pattern.sub(repl_layer_and_mm, s))
            continue

        # Если указаны только миллиметры
        mm_pat = re.compile(r"(\d+(?:[.,]\d+)?)\s*(mm|мм)", re.IGNORECASE)
        m_mm = mm_pat.search(s)
        if m_mm and ("swap" in s.lower() or "смен" in s.lower() or "layer" in s.lower() or "сло" in s.lower()):
            old_mm = float(m_mm.group(1).replace(",", "."))
            new_mm = round(old_mm + delta_z_mm, 2)
            new_layer = z_to_layer_num(new_mm, first_layer_h, layer_h)
            s_new = mm_pat.sub(f"{new_mm:.2f} \\2 (Слой #{new_layer})", s, count=1)
            out_lines.append(s_new)
            continue

        # Если указан только номер слоя
        lay_pat = re.compile(r"((?:layer|сло[ейя])\s*#?\s*)(\d+)", re.IGNORECASE)
        if lay_pat.search(s):
            out_lines.append(
                lay_pat.sub(lambda m: f"{m.group(1)}{int(m.group(2)) + delta_layers}", s, count=1)
            )
            continue

        out_lines.append(s)

    return out_lines


def build_25d_fallback_manifold(
    verts: np.ndarray,
    faces: np.ndarray,
    inner_bounds: List[float],
    grid_step: float = 0.14,
) -> m3d.Manifold:
    """
    Резервный 2.5D-реконструктор на случай, если пользовательский STL не является
    замкнутым 2-manifold (например, испорчен в стороннем редакторе).
    Строит точную высотную карту по верхним треугольникам и создаёт 100% замкнутый Manifold.
    """
    x0, y0, x1, y1 = inner_bounds
    pad = 1.0
    gx0, gy0, gx1, gy1 = x0 - pad, y0 - pad, x1 + pad, y1 + pad
    nx = int(math.ceil((gx1 - gx0) / grid_step)) + 1
    ny = int(math.ceil((gy1 - gy0) / grid_step)) + 1

    z_min_global = float(verts[:, 2].min())
    height_grid = np.full((ny, nx), z_min_global, dtype=np.float32)

    v0 = verts[faces[:, 0]]
    v1 = verts[faces[:, 1]]
    v2 = verts[faces[:, 2]]
    cross_z = (v1[:, 0] - v0[:, 0]) * (v2[:, 1] - v0[:, 1]) - (v1[:, 1] - v0[:, 1]) * (v2[:, 0] - v0[:, 0])
    top_f = faces[cross_z > 0.0]

    # Сэмплируем вершины, середины рёбер и центроиды верхних треугольников
    tv0 = verts[top_f[:, 0]]
    tv1 = verts[top_f[:, 1]]
    tv2 = verts[top_f[:, 2]]
    samples = np.vstack([
        tv0, tv1, tv2,
        0.5 * (tv0 + tv1),
        0.5 * (tv1 + tv2),
        0.5 * (tv2 + tv0),
        (tv0 + tv1 + tv2) / 3.0,
    ])

    ix = np.rint((samples[:, 0] - gx0) / grid_step).astype(np.int32)
    iy = np.rint((samples[:, 1] - gy0) / grid_step).astype(np.int32)
    in_b = (ix >= 0) & (ix < nx) & (iy >= 0) & (iy < ny)
    np.maximum.at(height_grid, (iy[in_b], ix[in_b]), samples[in_b, 2].astype(np.float32))

    # Заполняем одиночные пустые ячейки максимумом соседей 3x3 (морфологическое закрытие)
    from scipy.ndimage import grey_closing
    height_grid = grey_closing(height_grid, size=(3, 3))

    # Строим замкнутую триангулированную сетку: верхняя поверхность + нижняя плоскость + 4 боковые стенки
    xs = gx0 + np.arange(nx, dtype=np.float32) * grid_step
    ys = gy0 + np.arange(ny, dtype=np.float32) * grid_step
    XX, YY = np.meshgrid(xs, ys)

    n_grid = nx * ny
    top_verts = np.column_stack([XX.ravel(), YY.ravel(), height_grid.ravel()])
    bot_verts = np.column_stack([XX.ravel(), YY.ravel(), np.full(n_grid, z_min_global - 0.2, dtype=np.float32)])
    all_verts = np.vstack([top_verts, bot_verts]).astype(np.float32)

    r = np.arange(ny - 1, dtype=np.uint32)[:, None]
    c = np.arange(nx - 1, dtype=np.uint32)[None, :]
    i00 = (r * nx + c).ravel()
    i10 = i00 + 1
    i01 = i00 + nx
    i11 = i01 + 1

    # Верх (CCW сверху)
    t_top1 = np.column_stack([i00, i10, i11])
    t_top2 = np.column_stack([i00, i11, i01])
    # Низ (CW сверху = CCW снизу)
    b00, b10, b01, b11 = i00 + n_grid, i10 + n_grid, i01 + n_grid, i11 + n_grid
    t_bot1 = np.column_stack([b00, b11, b10])
    t_bot2 = np.column_stack([b00, b01, b11])

    side_tris = []
    # Нижний край y=0 (c от 0 до nx-2)
    c_idx = np.arange(nx - 1, dtype=np.uint32)
    u0, u1 = c_idx, c_idx + 1
    d0, d1 = u0 + n_grid, u1 + n_grid
    side_tris.append(np.column_stack([d0, d1, u1]))
    side_tris.append(np.column_stack([d0, u1, u0]))

    # Верхний край y=ny-1
    u0 = (ny - 1) * nx + c_idx
    u1 = u0 + 1
    d0, d1 = u0 + n_grid, u1 + n_grid
    side_tris.append(np.column_stack([d0, u0, u1]))
    side_tris.append(np.column_stack([d0, u1, d1]))

    # Левый край x=0
    r_idx = np.arange(ny - 1, dtype=np.uint32)
    u0 = r_idx * nx
    u1 = (r_idx + 1) * nx
    d0, d1 = u0 + n_grid, u1 + n_grid
    side_tris.append(np.column_stack([d0, u0, u1]))
    side_tris.append(np.column_stack([d0, u1, d1]))

    # Правый край x=nx-1
    u0 = r_idx * nx + (nx - 1)
    u1 = (r_idx + 1) * nx + (nx - 1)
    d0, d1 = u0 + n_grid, u1 + n_grid
    side_tris.append(np.column_stack([d0, d1, u1]))
    side_tris.append(np.column_stack([d0, u1, u0]))

    all_tris = np.vstack([t_top1, t_top2, t_bot1, t_bot2] + side_tris).astype(np.uint32)
    man = m3d.Manifold(m3d.Mesh(vert_properties=all_verts, tri_verts=all_tris))
    if man.status() != m3d.Error.NoError:
        raise RuntimeError(f"Fallback 2.5D manifold failed: {man.status()}")
    return man


def cut_hueforge_to_s25u(
    input_stl: str | Path,
    output_stl: str | Path,
    phone: str = "s25u",              # "s25u" | "a57"
    fit_mode: str = "cover",          # "cover" | "contain" | "none"
    scale_xy: float = 1.0,            # дополнительный множитель масштаба XY
    rotate_deg: float = 0.0,          # поворот в плоскости XY (град., против часовой)
    mirror_x: bool = False,           # отзеркалить по горизонтали
    offset_x_mm: float = 0.0,         # сдвиг картинки по X относительно центра окна (мм)
    offset_y_mm: float = 0.0,         # сдвиг картинки по Y относительно центра окна (мм)
    z_mode: str = "align_base",       # "align_base" | "target_top" | "manual"
    target_base_z_mm: float = 1.84,   # целевая высота подложки для align_base
    target_top_z_mm: float = 3.04,    # целевая полная высота для target_top
    manual_delta_z_mm: float = 0.0,   # ручной сдвиг Z для manual
    user_base_z_override: Optional[float] = None,  # если пользователь знает точную базу исходника
    swap_instructions_text: str = "",
) -> CutReport:
    t0 = time.time()
    contours, man_flange = load_template_assets(phone=phone)

    inner_x0, inner_y0, inner_x1, inner_y1 = contours["inner_bounds"]
    win_w = inner_x1 - inner_x0  # 71.80 мм
    win_h = inner_y1 - inner_y0  # 157.00 мм
    win_cx = 0.5 * (inner_x0 + inner_x1)  # 135.50 мм
    win_cy = 0.5 * (inner_y0 + inner_y1)  # 136.00 мм
    layer_h = float(contours["layer_h"])
    first_layer_h = float(contours["first_layer_h"])

    # 1. Загружаем исходный STL без удаления вырожденных мостиков HueForge!
    raw = trimesh.load(str(input_stl), process=False)
    if isinstance(raw, trimesh.Scene):
        raw = trimesh.util.concatenate(tuple(raw.geometry.values()))

    verts = np.array(raw.vertices, dtype=np.float64)
    faces = np.array(raw.faces, dtype=np.uint32)

    # Нормализуем Z так, чтобы низ исходной модели стоял на Z = 0.00
    in_min = verts.min(axis=0)
    in_max = verts.max(axis=0)
    in_size = (
        round(float(in_max[0] - in_min[0]), 3),
        round(float(in_max[1] - in_min[1]), 3),
        round(float(in_max[2] - in_min[2]), 3),
    )
    verts[:, 2] -= in_min[2]

    # 2. Определяем базовую толщину (Min Depth) исходного HueForge
    detected_base_z = (
        float(user_base_z_override)
        if user_base_z_override is not None
        else detect_hueforge_base_z(verts, faces)
    )

    # 3. Трансформации ТОЛЬКО в плоскости XY (Z не масштабируется!)
    src_cx = 0.5 * (in_min[0] + in_max[0])
    src_cy = 0.5 * (in_min[1] + in_max[1])
    verts[:, 0] -= src_cx
    verts[:, 1] -= src_cy

    if mirror_x:
        verts[:, 0] *= -1.0
        faces = faces[:, [0, 2, 1]]  # сохраняем внешнюю ориентацию нормалей

    if abs(rotate_deg) > 1e-6:
        rad = math.radians(rotate_deg)
        ca, sa = math.cos(rad), math.sin(rad)
        x_new = verts[:, 0] * ca - verts[:, 1] * sa
        y_new = verts[:, 0] * sa + verts[:, 1] * ca
        verts[:, 0] = x_new
        verts[:, 1] = y_new

    # Пересчитываем габариты после поворота для авто-вписывания
    rot_min_x, rot_max_x = float(verts[:, 0].min()), float(verts[:, 0].max())
    rot_min_y, rot_max_y = float(verts[:, 1].min()), float(verts[:, 1].max())
    rot_w = max(rot_max_x - rot_min_x, 1e-6)
    rot_h = max(rot_max_y - rot_min_y, 1e-6)
    # Центрируем после поворота
    verts[:, 0] -= 0.5 * (rot_min_x + rot_max_x)
    verts[:, 1] -= 0.5 * (rot_min_y + rot_max_y)

    if fit_mode == "cover":
        # Небольшой запас +0.2 мм чтобы исключить микрощели на краях окна
        auto_s = max((win_w + 0.2) / rot_w, (win_h + 0.2) / rot_h)
    elif fit_mode == "contain":
        auto_s = min(win_w / rot_w, win_h / rot_h)
    else:
        auto_s = 1.0

    final_scale_xy = auto_s * float(scale_xy)
    verts[:, 0] = verts[:, 0] * final_scale_xy + win_cx + float(offset_x_mm)
    verts[:, 1] = verts[:, 1] * final_scale_xy + win_cy + float(offset_y_mm)

    # 4. Вычисляем Z-сдвиг (кратный слою 0.08 мм!)
    in_height_z = float(verts[:, 2].max())
    if z_mode == "align_base":
        raw_dz = target_base_z_mm - detected_base_z
        delta_z = round(raw_dz / layer_h) * layer_h
        # Гарантируем, что подложка выше замкового бортика 1.60 мм минимум на 1 слой (1.68 мм)
        if detected_base_z + delta_z < 1.68 - 1e-6:
            delta_z = math.ceil((1.68 - detected_base_z) / layer_h) * layer_h
    elif z_mode == "target_top":
        raw_dz = target_top_z_mm - in_height_z
        delta_z = round(raw_dz / layer_h) * layer_h
        if detected_base_z + delta_z < 1.68 - 1e-6:
            delta_z = math.ceil((1.68 - detected_base_z) / layer_h) * layer_h
    elif z_mode == "manual":
        delta_z = round(float(manual_delta_z_mm) / layer_h) * layer_h
    else:
        raise ValueError(f"Unknown z_mode: {z_mode}")

    delta_z = round(float(delta_z), 4)
    verts[:, 2] += delta_z
    effective_base_z = round(detected_base_z + delta_z, 3)

    # 5. Строим Manifold исходного HueForge (или 2.5D fallback для битых STL)
    used_fallback = False
    v32 = verts.astype(np.float32)
    uniq_v, inv = np.unique(v32, axis=0, return_inverse=True)
    f32 = inv[faces].astype(np.uint32)
    man_hf = m3d.Manifold(m3d.Mesh(vert_properties=uniq_v, tri_verts=f32))

    if man_hf.status() != m3d.Error.NoError or man_hf.num_tri() == 0:
        used_fallback = True
        man_hf = build_25d_fallback_manifold(verts, faces, contours["inner_bounds"], grid_step=0.14)

    # 6. Строим замковую базу чехла + вырезающую призму окна
    cs_inner = m3d.CrossSection([contours["p_inner"]])
    cs_relief = m3d.CrossSection([contours["p_relief"]])

    # Внутренняя подложка заполняет минимум до 1.68 мм (или до delta_z + 0.12 мм, чтобы не было пустоты под поднятым STL,
    # но гарантированно НЕ выше рельефных впадин effective_base_z!)
    if fit_mode == "contain":
        # Если картинка меньше окна, заполняем фон вокруг неё на уровне effective_base_z (до 1.84 мм)
        inner_fill_top = max(1.68, min(1.84, effective_base_z))
    else:
        inner_fill_top = max(1.64, delta_z + 0.12)
        if effective_base_z > 1.64:
            inner_fill_top = min(inner_fill_top, effective_base_z - 0.01)
            inner_fill_top = max(inner_fill_top, max(1.62, delta_z + 0.04))

    inner_base_h = max(0.04, inner_fill_top - 1.60)
    man_inner_base = m3d.Manifold.extrude(cs_inner, inner_base_h).translate([0.0, 0.0, 1.60])
    man_locking_base = man_flange + man_inner_base

    # Вырезаем HueForge по контуру окна (начиная с Z = min(1.50, delta_z + 0.02))
    clip_z_bottom = max(0.40, min(1.50, delta_z))
    clip_height = max(20.0, float(verts[:, 2].max()) + 5.0)
    man_clip_prism = m3d.Manifold.extrude(cs_relief, clip_height).translate([0.0, 0.0, clip_z_bottom])

    man_cropped_hf = man_hf ^ man_clip_prism
    man_result = man_locking_base + man_cropped_hf

    if man_result.status() != m3d.Error.NoError:
        raise RuntimeError(f"Boolean CSG failed with status: {man_result.status()}")

    # 7. Экспортируем готовый водонепроницаемый STL
    out_mesh = man_result.to_mesh()
    out_verts = np.array(out_mesh.vert_properties)[:, :3]
    out_faces = np.array(out_mesh.tri_verts)

    out_tm = trimesh.Trimesh(vertices=out_verts, faces=out_faces, process=False)
    output_stl = Path(output_stl)
    output_stl.parent.mkdir(parents=True, exist_ok=True)
    out_tm.export(str(output_stl))

    out_min = out_verts.min(axis=0)
    out_max = out_verts.max(axis=0)
    out_size = (
        round(float(out_max[0] - out_min[0]), 3),
        round(float(out_max[1] - out_min[1]), 3),
        round(float(out_max[2] - out_min[2]), 3),
    )

    translated_swaps = translate_swap_instructions(
        swap_instructions_text,
        delta_z_mm=delta_z,
        first_layer_h=first_layer_h,
        layer_h=layer_h,
    )

    elapsed = round(time.time() - t0, 3)
    return CutReport(
        phone_id=phone,
        input_size_mm=in_size,
        detected_base_z_mm=detected_base_z,
        applied_scale_xy=round(final_scale_xy, 4),
        applied_rotate_deg=round(float(rotate_deg), 2),
        applied_mirror_x=bool(mirror_x),
        applied_offset_xy_mm=(round(float(offset_x_mm), 3), round(float(offset_y_mm), 3)),
        delta_z_mm=delta_z,
        delta_layers=int(round(delta_z / layer_h)),
        effective_base_z_mm=effective_base_z,
        output_size_mm=out_size,
        output_triangles=int(len(out_faces)),
        is_watertight=(man_result.status() == m3d.Error.NoError and man_result.volume() > 0),
        used_fallback_25d=used_fallback,
        elapsed_sec=elapsed,
        translated_swaps=translated_swaps,
    )


def main():
    parser = argparse.ArgumentParser(
        description="Обрезка любого HueForge STL под чехол Samsung Galaxy S25 Ultra / Galaxy A57"
    )
    parser.add_argument("input_stl", help="Путь к исходному HueForge .stl")
    parser.add_argument("-o", "--output", required=True, help="Путь для сохранения готового .stl")
    parser.add_argument(
        "--phone",
        choices=list(PHONE_PROFILES.keys()),
        default="a57",
        help="Модель смартфона: a57 (Galaxy A57 5G), a32_4g (Galaxy A32 4G) или s25u (Galaxy S25 Ultra)",
    )
    parser.add_argument(
        "--fit",
        choices=["cover", "contain", "none"],
        default="cover",
        help="Режим вписывания в окно (по умолчанию: cover — заполнить без полей)",
    )
    parser.add_argument("--scale-xy", type=float, default=1.0, help="Доп. масштаб XY (по умолчанию 1.0)")
    parser.add_argument("--rotate", type=float, default=0.0, help="Поворот XY в градусах (0, 90, 180, 270...)")
    parser.add_argument("--mirror-x", action="store_true", help="Отзеркалить по горизонтали")
    parser.add_argument("--offset-x", type=float, default=0.0, help="Сдвиг по X в мм")
    parser.add_argument("--offset-y", type=float, default=0.0, help="Сдвиг по Y в мм")
    parser.add_argument(
        "--z-mode",
        choices=["align_base", "target_top", "manual"],
        default="align_base",
        help="Режим Z-выравнивания подложки (БЕЗ масштабирования Z!)",
    )
    parser.add_argument("--target-base-z", type=float, default=1.84, help="Целевая база Z мм (по умолч. 1.84)")
    parser.add_argument("--target-top-z", type=float, default=3.04, help="Целевой верх Z мм (по умолч. 3.04)")
    parser.add_argument("--delta-z", type=float, default=0.0, help="Ручной сдвиг Z мм (для --z-mode manual)")
    parser.add_argument("--source-base-z", type=float, default=None, help="Явно указать Min Depth исходника (мм)")
    parser.add_argument("--swaps", type=str, default="", help="Текст Swap Instructions из HueForge для пересчёта")

    args = parser.parse_args()
    report = cut_hueforge_to_s25u(
        input_stl=args.input_stl,
        output_stl=args.output,
        phone=args.phone,
        fit_mode=args.fit,
        scale_xy=args.scale_xy,
        rotate_deg=args.rotate,
        mirror_x=args.mirror_x,
        offset_x_mm=args.offset_x,
        offset_y_mm=args.offset_y,
        z_mode=args.z_mode,
        target_base_z_mm=args.target_base_z,
        target_top_z_mm=args.target_top_z,
        manual_delta_z_mm=args.delta_z,
        user_base_z_override=args.source_base_z,
        swap_instructions_text=args.swaps,
    )
    print(json.dumps(asdict(report), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
