# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Marco Sumari Tellez and IngeTrazo contributors.
"""The 3djlchb edition's own viewport work, in one mixin module of its own.

Upstream split views/viewport.py into a module per job (#901). What only
this fork has — the active scene and layer labels, overlay switches and
Face Orientation, edges behind the eye clipped for the snap, the precise
snap candidate, recovery from a lost GL context, multi-draw spans — lives
here, so an upstream merge never conflicts with it. The methods upstream
also has stay in upstream's modules, with this fork's changes merged in.
"""
from __future__ import annotations

import math
import os
import weakref

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QVector3D

from core.i18n import tr
from core.inference import InferenceEngine
from views.viewport._support import GL_TRIANGLES, _SnapEdge, _cache_ver

_SNAP_DEBUG = bool(os.environ.get("INGETRAZO_SNAP_DEBUG"))
_VBO_WRITE_BATCH = 8 << 20
_MESH_ID_SETS = weakref.WeakKeyDictionary()
SCENE_LABEL_BG = QColor(75, 85, 99, 217)
SCENE_LABEL_PREFIX = QColor(255, 255, 255)
SCENE_LABEL_NAME = QColor(147, 197, 253)
SCENE_LABEL_NONE = QColor(251, 146, 60)
SCENE_LABEL_MISSING = QColor(252, 99, 99)


def _segments_px(vp, A, B):
    """``vp._project_segments_px`` — or, on the bare stand-ins of the
    tests, the two ends projected as before."""
    fn = getattr(vp, "_project_segments_px", None)
    if fn is not None:
        return fn(A, B)
    ax, ay, oka = vp._project_px(A)
    bx, by, okb = vp._project_px(B)
    return ax, ay, bx, by, oka & okb


class _GLDraw:
    """``glMultiDrawArrays``, which PySide 6 does not expose usably (with
    Python lists it draws only the first run), taken from the CURRENT
    context through ``getProcAddress`` and called with ctypes. Resolved
    once per context in ``initializeGL``; missing, the draw falls back to
    the plain per-span loop, exactly as before."""

    def __init__(self, ctx) -> None:
        import ctypes
        import sys
        ftype = ctypes.WINFUNCTYPE if sys.platform == "win32" \
            else ctypes.CFUNCTYPE

        def get(name, *argtypes):
            try:
                addr = int(ctx.getProcAddress(name.encode()) or 0)
            except Exception:  # noqa: BLE001 — a missing entry is a fallback
                addr = 0
            return ftype(None, *argtypes)(addr) if addr else None
        u, i, ptr = ctypes.c_uint, ctypes.c_int, ctypes.c_void_p
        self.multi_arrays = get("glMultiDrawArrays", u, ptr, ptr, i)

    def multi_draw_arrays(self, mode, spans) -> None:
        import numpy as np
        a = np.asarray(spans, dtype=np.int32).reshape(-1, 2)
        first = np.ascontiguousarray(a[:, 0])
        count = np.ascontiguousarray(a[:, 1])
        self.multi_arrays(mode, first.ctypes.data, count.ctypes.data, len(a))


def _vcol_soup(entry) -> bytes:
    """A chunk's opaque faces as the triangle soup (pos+rgb per corner) —
    for the passes that draw arrays (instanced prototypes, previews,
    ghosts). Memoised on the entry against the vertex bytes it came from,
    so a shifted chunk recomputes it."""
    ix = entry.get("vcol_ix")
    raw = entry["vcol"]
    if ix is None:
        return raw                      # an entry still in soup form
    memo = entry.get("_soup")
    if memo is not None and memo[0] is raw and memo[1] is ix:
        return memo[2]
    import numpy as np
    rows = np.frombuffer(raw, dtype=np.float32).reshape(-1, 6)
    soup = rows[np.frombuffer(ix, dtype=np.uint32)].tobytes() if ix else b""
    entry["_soup"] = (raw, ix, soup)
    return soup


def _mesh_id_sets(mesh):
    """``(edge ids, face ids)`` of ``mesh`` as sets, rebuilt only when the
    mesh changed: every mutation primitive bumps ``_mut_serial``, and the
    counts guard anything that slips past it. Weakly keyed, so a closed
    document's meshes take their sets with them."""
    key = (getattr(mesh, "_mut_serial", None), len(mesh.edges),
           len(mesh.faces))
    try:
        hit = _MESH_ID_SETS.get(mesh)
    except TypeError:                 # not weak-referenceable (test stubs)
        return set(map(id, mesh.edges)), set(map(id, mesh.faces))
    if hit is None or hit[0] != key:
        hit = (key, set(map(id, mesh.edges)), set(map(id, mesh.faces)))
        _MESH_ID_SETS[mesh] = hit
    return hit[1], hit[2]


class Edition3djlchbMixin:
    """Viewport methods only the 3djlchb edition has."""

    #: The drawing cache's file suffix: this edition's chunks carry keys the
    #: official build's do not (the object bake's vcol_ix), so they are kept
    #: apart from the files an older layout left (views/viewport/chunks.py).
    _CHUNK_CACHE_EXT = ".chunk3"
    #: Clip-space w below which a segment's end counts as behind the eye.
    _SEG_CLIP_W = 1e-3
    #: The snaps a stand-in point may keep (see ``_snap_at``).
    _POINT_SNAPS = InferenceEngine._NAMED_SNAPS | {"on_line"}

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        self._place_overlay_button()

    def _build_overlay_button(self) -> None:
        """The «Overlays» button in the top-right corner and its drop-down:
        a checkbox per overlay. The menu stays open while the boxes are
        ticked (one look at the model, several switches), as the classic
        overlay popover does."""
        from PySide6.QtWidgets import (QCheckBox, QMenu, QToolButton,
                                       QWidgetAction)
        btn = QToolButton(self)
        btn.setObjectName("viewportOverlayButton")
        btn.setText(tr("Overlays"))
        btn.setToolTip(tr("What the viewport shows over the model"))
        btn.setPopupMode(QToolButton.InstantPopup)
        btn.setCursor(Qt.ArrowCursor)
        btn.setStyleSheet(
            "QToolButton#viewportOverlayButton {"
            " background: rgba(40, 42, 46, 200); color: #e8e8e8;"
            " border: 1px solid rgba(255, 255, 255, 40); border-radius: 4px;"
            " padding: 3px 18px 3px 8px; }"
            "QToolButton#viewportOverlayButton:hover {"
            " background: rgba(60, 63, 68, 220); }"
            "QToolButton#viewportOverlayButton::menu-indicator {"
            " subcontrol-origin: padding; subcontrol-position: right center;"
            " right: 5px; }")
        menu = QMenu(btn)
        box = QCheckBox(tr("Face Orientation"), menu)
        box.setToolTip(tr("Blue: the front of a face. Red: its back, an "
                          "inverted face or the inside of a solid."))
        box.setStyleSheet("QCheckBox { padding: 4px 10px; }")
        box.setChecked(self.show_face_orientation)
        box.toggled.connect(self.set_face_orientation)
        act = QWidgetAction(menu)
        act.setDefaultWidget(box)
        menu.addAction(act)
        btn.setMenu(menu)
        self._overlay_button = btn
        self._face_orient_box = box
        self._place_overlay_button()
        btn.setVisible(self.overlay_visible("button"))

    @property
    def overlays_enabled(self) -> bool:
        """Preferences ▸ Interface ▸ «Enable overlays in the 3D Viewport»."""
        state = getattr(self, "overlay_state", None)
        return True if state is None else state.enabled

    def overlay_visible(self, key: str) -> bool:
        """A built-in overlay: the master switch, its group (native or
        community) and its own. Exports keep their own presentation."""
        if getattr(self, "_export_size", None) is not None:
            return True
        state = getattr(self, "overlay_state", None)
        return True if state is None else state.visible(key)

    def ext_overlay_visible(self, extension: str, name: str) -> bool:
        """An extension's overlay — always in the community group."""
        if getattr(self, "_export_size", None) is not None:
            return True
        state = getattr(self, "overlay_state", None)
        return True if state is None else state.ext_visible(extension, name)

    def reload_overlay_settings(self, settings=None) -> None:
        from core.overlay_settings import load
        self.overlay_state = load(settings)
        self.show_face_orientation = self.overlay_state.items["face_orientation"]
        box = self._face_orient_box
        box.blockSignals(True)
        box.setChecked(self.show_face_orientation)
        box.blockSignals(False)
        self._overlay_button.setVisible(self.overlay_visible("button"))
        self.update()

    def _place_overlay_button(self) -> None:
        btn = getattr(self, "_overlay_button", None)
        if btn is None:
            return
        btn.adjustSize()
        btn.move(max(self.width() - btn.width() - 8, 0), 8)
        btn.raise_()

    def set_face_orientation(self, on: bool) -> None:
        """Overlays ▸ Face Orientation on or off."""
        on = bool(on)
        if on == self.show_face_orientation:
            return
        self.show_face_orientation = on
        self.overlay_state.items["face_orientation"] = on
        from PySide6.QtCore import QSettings
        QSettings().setValue("overlays/face_orientation", on)
        box = getattr(self, "_face_orient_box", None)
        if box is not None and box.isChecked() != on:
            box.setChecked(on)
        self.update()

    def _face_orientation_on(self) -> bool:
        # An overlay is for looking at the model, never part of a picture
        # of it: exports and printed sheets render without it.
        return (self.overlay_visible("face_orientation")
                and bool(getattr(self, "show_face_orientation", False))
                and getattr(self, "_export_size", None) is None)

    def _on_context_lost(self) -> None:
        """The context's farewell: free the per-prototype GPU entries while
        it can still take them back, then forget every GL-bound object."""
        draws = getattr(self, "_proto_draw", None)
        if draws:
            self.makeCurrent()
            try:
                for entry in draws.values():
                    try:
                        self._destroy_proto_draw_entry(entry)
                    except Exception:  # noqa: BLE001 — never block teardown
                        pass
            finally:
                self.doneCurrent()
        self._drop_gl_state()

    def _drop_gl_state(self) -> None:
        """Forget every object that lives in the CURRENT GL context, so the
        next paint rebuilds it in whatever context it gets.

        Without this a recreated context drew with the old one's buffers:
        the instanced components (their own VAOs per prototype) crashed the
        app with an access violation or lost their textures, and the
        consolidated buffers believed they were already uploaded
        (``_vbo_parts``) and sent nothing. CPU-side caches (chunks, pick
        index) stay: only what the GPU held is dropped."""
        draws = getattr(self, "_proto_draw", None)
        if isinstance(draws, dict):
            draws.clear()                 # objects die with their context
        self._proto_draw_fast = None
        parts = getattr(self, "_vbo_parts", None)
        if isinstance(parts, dict):
            parts.clear()
        self._edges_version = -1          # resync every consolidated VBO
        cache = getattr(self, "_tex_cache", None)
        if isinstance(cache, dict):
            cache.clear()
        tiles = getattr(self, "_tile_textures", None)
        if isinstance(tiles, dict):
            tiles.clear()
        self._terrain_texture = None
        self._photo_textures = []
        for name in ("_scene_fbo", "_fbo_size", "_shadow_fbo", "_shadow_key",
                     "_depth_fbo", "_tile_geom", "_sil_last", "_ghost_key",
                     "_img_vao", "_img_vbo",
                     "_pv_edges_vao", "_pv_edges_vbo", "_pv_vcol_vao",
                     "_pv_vcol_vbo", "_pv_tex_vao", "_pv_tex_vbo",
                     "_ghost_edges_vao", "_ghost_edges_vbo",
                     "_ghost_vcol_vao", "_ghost_vcol_vbo",
                     "_ghost_tex_vao", "_ghost_tex_vbo"):
            if hasattr(self, name):
                setattr(self, name, None)
        # Terrain and survey live in their own VBOs: upload them again into
        # the new context on the next paint.
        self._gl_reupload = True
        self.update()

    def _reupload_after_context_loss(self) -> None:
        """Put the terrain and the photogrammetric survey back on the GPU
        after a context change (``_drop_gl_state``)."""
        self._gl_reupload = False
        terrain = getattr(self, "_terrain_src", None)
        if terrain is not None:
            self.upload_terrain(terrain)
        photo = getattr(self, "_photo_src", None)
        if photo is not None:
            self.upload_photo_mesh(*photo)

    def _draw_spans(self, mode, spans, lo=None, hi=None) -> None:
        """Draw array ``spans`` (``[(first, count)]``) of the bound VAO —
        those starting in ``[lo, hi)`` when given — in ONE
        ``glMultiDrawArrays`` call instead of a Python loop of draws."""
        sel = [(f, c) for f, c in spans
               if c and (lo is None or f >= lo) and (hi is None or f < hi)]
        if not sel:
            return
        glx = getattr(self, "_glx", None)
        if len(sel) > 1 and glx is not None and glx.multi_arrays is not None:
            glx.multi_draw_arrays(mode, sel)
            return
        for f, c in sel:
            self._gl.glDrawArrays(mode, f, c)

    def _draw_face_spans(self, spans, lo=None, hi=None) -> None:
        """The opaque faces' spans (soup corners) from the bound faces VAO."""
        self._draw_spans(GL_TRIANGLES, spans, lo, hi)

    def active_scene_label(self):
        """What the top-left scene label says:

        - ``(«Scene:», name)`` while the camera stands where the active
          scene put it;
        - ``(«No scene», None)`` once it has moved away (an orbit, pan or
          zoom), or when no scene is active — Update then writes the
          current view into the active scene and the name comes back;
        - ``(«No scene exists», None)`` in a document without scenes, drawn
          in red: a new file says so from the start (2026-10-08) instead of
          showing no label at all."""
        scene = self.scene
        views = getattr(scene, "saved_views", None) or ()
        if not views:
            return tr("No scene exists"), None
        view = getattr(scene, "active_view", None)
        if view is not None and view in views:
            match = getattr(view, "matches_camera", None)
            if match is None or match(self.camera):
                return tr("Scene:"), view.name
        return tr("No scene"), None

    def _label_top(self) -> float:
        """Where the transient top-left labels start: under the scene label
        when one is showing."""
        return getattr(self, "_top_left_y", 0.0)

    def active_layer_label(self):
        """``(«Active layer:», name)`` for the top-left layer label — the
        layer new geometry is drawn on (see ``core.layers.active_layer``)."""
        from core.layers import active_layer
        return tr("Active layer:"), active_layer(self.scene)

    def _draw_label_pill(self, painter: QPainter, x: float, y: float,
                         prefix: str, name, color=None) -> tuple:
        """One top-left label: a grey pill with ``prefix`` in white and
        ``name`` in light blue — or, when ``name`` is ``None``, ``prefix``
        alone in orange (the «No scene» state) or in ``color``. Returns
        ``(right, bottom)`` of the pill."""
        font = QFont()
        font.setPointSize(9)
        font.setBold(True)
        fm = QFontMetrics(font)
        pad_x, pad_y = 10.0, 5.0
        gap = fm.horizontalAdvance(" ")
        w_prefix = fm.horizontalAdvance(prefix)
        w = pad_x * 2 + w_prefix
        if name is not None:
            w += gap + fm.horizontalAdvance(name)
        h = pad_y * 2 + fm.height()
        painter.save()
        painter.setPen(Qt.NoPen)
        painter.setBrush(SCENE_LABEL_BG)
        painter.drawRoundedRect(QRectF(x, y, w, h), 6.0, 6.0)
        painter.setFont(font)
        base = y + pad_y + fm.ascent()
        if name is None:
            painter.setPen(QPen(color if color is not None
                                else SCENE_LABEL_NONE))
            painter.drawText(QPointF(x + pad_x, base), prefix)
        else:
            painter.setPen(QPen(SCENE_LABEL_PREFIX))
            painter.drawText(QPointF(x + pad_x, base), prefix)
            painter.setPen(QPen(SCENE_LABEL_NAME))
            painter.drawText(QPointF(x + pad_x + w_prefix + gap, base), name)
        painter.restore()
        return x + w, y + h

    def _draw_active_scene_label(self, painter: QPainter) -> float:
        """The top-left labels, side by side: «Scene: <name>» (or «No
        scene»; «No scene exists» in red without scenes) and, to its right,
        «Active layer: <name>» — which scene you are looking at and which
        layer you are drawing on were never said anywhere. Returns the y
        the transient top-left labels should start from."""
        x, y, spacing = 10.0, 10.0, 8.0
        bottom = 0.0
        scene_label = self.active_scene_label()
        if self.overlay_visible("scene") and scene_label is not None:
            no_scenes = not (getattr(self.scene, "saved_views", None) or ())
            right, bottom = self._draw_label_pill(
                painter, x, y, *scene_label,
                color=SCENE_LABEL_MISSING if no_scenes else None)
            x = right + spacing
        if self.overlay_visible("layer"):
            _right, b = self._draw_label_pill(painter, x, y,
                                            *self.active_layer_label())
            bottom = max(bottom, b)
        return bottom

    def _section_fill_texture(self, style):
        """The style's section-fill texture, ready to bind — ``None`` for
        the flat colour (or a texture file that is not on this machine)."""
        stored = getattr(style, "section_fill_texture", "")
        if not stored or self._section_tex_vao is None:
            return None
        from core.style import texture_path
        path = texture_path(stored)
        return self._get_texture(str(path)) if path is not None else None

    def _snap_depth(self, p: QVector3D) -> float:
        """How far ``p`` lies from the camera along what it sees — the snap
        engine's tie-break between points that share a pixel."""
        cam = self.camera
        if cam.perspective:
            return (p - cam.eye()).length()
        return QVector3D.dotProduct(p - cam.eye(), cam.forward())

    def _parallel_ray(self, x: float, y: float):
        """The parallel view's ray through a pixel, worked in double
        precision from the camera itself and starting just behind the model.

        Unprojected through the matrices, the ray started on the near plane
        of the parallel projection — 10 km behind the eye, where single
        precision only tells millimetres apart — so every point the cursor
        put on a face, an edge's plane or a guide came back up to 1.6 mm off
        it in a parallel view and exact in perspective (measured 2026-10-07).
        The direction is the sight line; the origin sits on the eye's plane
        moved back past everything the view can show."""
        cam = self.camera
        w = max(self.width(), 1)
        h = max(self.height(), 1)
        ndc_x = 2.0 * x / w - 1.0
        ndc_y = 1.0 - 2.0 * y / h
        cp, sp = math.cos(cam.pitch), math.sin(cam.pitch)
        cy, sy = math.cos(cam.yaw), math.sin(cam.yaw)
        d = cam.distance
        t = cam.target
        ex, ey, ez = t.x() + d * cp * cy, t.y() + d * cp * sy, t.z() + d * sp
        fx, fy, fz = -cp * cy, -cp * sy, -sp
        up = cam.up_vector()
        ux, uy, uz = up.x(), up.y(), up.z()
        rx, ry, rz = fy * uz - fz * uy, fz * ux - fx * uz, fx * uy - fy * ux
        rl = math.sqrt(rx * rx + ry * ry + rz * rz)
        if rl < 1e-12:
            return None
        rx, ry, rz = rx / rl, ry / rl, rz / rl
        vx, vy, vz = ry * fz - rz * fy, rz * fx - rx * fz, rx * fy - ry * fx
        half_h = d * math.tan(math.radians(cam.fov_deg) / 2.0)
        half_w = half_h * cam.aspect
        px = ex + rx * ndc_x * half_w + vx * ndc_y * half_h
        py = ey + ry * ndc_x * half_w + vy * ndc_y * half_h
        pz = ez + rz * ndc_x * half_w + vz * ndc_y * half_h
        back = self._parallel_back(px, py, pz)
        return (QVector3D(px - fx * back, py - fy * back, pz - fz * back),
                QVector3D(fx, fy, fz))

    def _parallel_back(self, px: float, py: float, pz: float) -> float:
        """How far behind a point of the eye's plane a parallel ray must
        start to have the whole model in front of it: past the model's
        bounding sphere, seen from that point, plus the camera distance."""
        key = _cache_ver(self)
        cached = getattr(self, "_parallel_bounds", None)
        if cached is None or cached[0] != key:
            try:
                lo, hi = self.scene.bounds()
            except Exception:  # noqa: BLE001 — stub scenes in tests
                lo = hi = None
            if lo is None or hi is None:
                sphere = (0.0, 0.0, 0.0, 0.0)
            else:
                c = (lo + hi) * 0.5
                sphere = (c.x(), c.y(), c.z(), (hi - lo).length() * 0.5)
            cached = self._parallel_bounds = (key, sphere)
        cx, cy, cz, rad = cached[1]
        gap = math.sqrt((px - cx) ** 2 + (py - cy) ** 2 + (pz - cz) ** 2)
        return gap + rad + self.camera.distance + 1.0

    def _project_segments_px(self, A, B):
        """Batch world segments (N, 3) × 2 → ``(ax, ay, bx, by, ok)``, each
        cut where it passes behind the eye instead of dropped whole.

        Projecting the two ends alone threw away every edge with one end
        behind the camera — with the camera close to a long wall, the very
        edges under the cursor: its top and its foot ran past the eye, read
        «En cara» and could not be snapped or clicked, while the short
        upright at the corner could (Marco's video, 2026-10-07). Clip
        coordinates are linear along a segment, so the cut is exact; ``ok``
        is False only when the whole segment is behind."""
        import numpy as np
        M = self._np_mvp()
        ca = A @ M[:, :3].T + M[:, 3]
        cb = B @ M[:, :3].T + M[:, 3]
        wa, wb = ca[:, 3], cb[:, 3]
        eps = self._SEG_CLIP_W
        ok = (wa > eps) | (wb > eps)
        cut_a = ok & (wa <= eps)
        cut_b = ok & (wb <= eps)
        if cut_a.any() or cut_b.any():
            with np.errstate(divide="ignore", invalid="ignore"):
                ta = np.where(cut_a, (eps - wa) / (wb - wa), 0.0)
                tb = np.where(cut_b, (eps - wb) / (wa - wb), 0.0)
            ca, cb = ca + (cb - ca) * ta[:, None], cb + (ca - cb) * tb[:, None]
            wa, wb = ca[:, 3], cb[:, 3]
        sa = np.where(ok, wa, 1.0)
        sb = np.where(ok, wb, 1.0)
        w, h = self.width(), self.height()
        ax = (ca[:, 0] / sa * 0.5 + 0.5) * w
        ay = (1.0 - (ca[:, 1] / sa * 0.5 + 0.5)) * h
        bx = (cb[:, 0] / sb * 0.5 + 0.5) * w
        by = (1.0 - (cb[:, 1] / sb * 0.5 + 0.5)) * h
        return ax, ay, bx, by, ok

    def _front_part(self, a: QVector3D, b: QVector3D):
        """``(a', b', cut_a, cut_b)``: the part of world segment ``a``–``b``
        in front of the eye, worked in double precision, or ``None`` when
        all of it is behind."""
        M = self._np_mvp()
        wa = (M[3, 0] * a.x() + M[3, 1] * a.y() + M[3, 2] * a.z() + M[3, 3])
        wb = (M[3, 0] * b.x() + M[3, 1] * b.y() + M[3, 2] * b.z() + M[3, 3])
        eps = self._SEG_CLIP_W
        if wa <= eps and wb <= eps:
            return None
        if wa > eps and wb > eps:
            return a, b, False, False
        if wa <= eps:
            t = (eps - wa) / (wb - wa)
            return (QVector3D(a.x() + (b.x() - a.x()) * t,
                              a.y() + (b.y() - a.y()) * t,
                              a.z() + (b.z() - a.z()) * t), b, True, False)
        t = (eps - wb) / (wa - wb)
        return (a, QVector3D(b.x() + (a.x() - b.x()) * t,
                             b.y() + (a.y() - b.y()) * t,
                             b.z() + (a.z() - b.z()) * t), False, True)

    def _front_snap_edge(self, e):
        """``e`` as the snap engine should see it: itself when all of it is
        in front of the eye, ``None`` when all of it is behind, else a
        pseudo-edge on its front part that keeps its context and knows its
        cut end is not an endpoint (the snap read the two ends and dropped
        the edge when one did not project)."""
        part = self._front_part(e.a, e.b)
        if part is None:
            return None
        a, b, cut_a, cut_b = part
        if not (cut_a or cut_b):
            return e
        return _SnapEdge(a, b, in_group=bool(getattr(e, "in_group", False)),
                         context=getattr(e, "context", None),
                         group=getattr(e, "group", None),
                         clip_a=cut_a or bool(getattr(e, "clip_a", False)),
                         clip_b=cut_b or bool(getattr(e, "clip_b", False)),
                         full=getattr(e, "full", None) or (e.a, e.b))

    def _hidden_layers_hold_edges(self) -> bool:
        """Whether some layer is switched off — then the snap scene leaves
        out the loose edges on it (a line on a hidden layer attracted the
        cursor, invisibly). A walk over the few layers, never the edges:
        the filter itself runs on the bounded list near the cursor."""
        return any(not getattr(ly, "visible", True)
                   for ly in getattr(self.scene, "layers", ()) or ())

    def _loose_edges_behind_eye(self) -> frozenset:
        """ids of the loose edges with an end behind the camera — the few
        :meth:`_snap_scene` must clip — in one vectorised pass, cached
        while the scene and the camera stand still."""
        idx = self._pick_index(near="skip")
        if getattr(idx, "edge_a", None) is None or not len(idx.edge_a):
            return frozenset()
        M = self._np_mvp()
        key = (self.scene.version, id(self.scene.mesh), M.tobytes())
        cached = getattr(self, "_behind_eye_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        import numpy as np
        eps = self._SEG_CLIP_W
        wa = idx.edge_a @ M[3, :3] + M[3, 3]
        wb = idx.edge_b @ M[3, :3] + M[3, 3]
        edges = idx.edges
        ids = frozenset(id(edges[int(i)])
                        for i in np.flatnonzero((wa <= eps) | (wb <= eps)))
        self._behind_eye_cache = (key, ids)
        return ids

    def _snap_debug(self, px: float, py: float, snap) -> None:
        """INGETRAZO_SNAP_DEBUG=1: when the snap lands on a face (or on
        nothing) with an edge close to the cursor, write WHY to
        ``ingetrazo-snap-debug.jsonl`` in the log folder — every edge near
        the cursor, how far it projects, whether it was taken as hidden and
        by how much, plus the camera, the style and the open context. A
        snap that misses on one machine and not on another is answered by
        the numbers of the machine where it misses."""
        if snap.kind not in ("on_face", "none", "axis_inference"):
            return
        import json
        import time
        now = time.monotonic()
        if now - getattr(self, "_snap_debug_t", 0.0) < 0.25:
            return
        from core.snap import _closest_on_segment_2d, _lerp_on_segment
        try:
            scene_edges = self._snap_scene(px, py).edges
        except Exception as exc:  # noqa: BLE001 — a probe must not break input
            scene_edges, err = [], repr(exc)
        else:
            err = None
        near = []
        eye = self.camera.eye()
        for e in scene_edges:
            pa, pb = self._world_to_pixel(e.a), self._world_to_pixel(e.b)
            if pa is None or pb is None:
                near.append({"a": e.a.toTuple(), "b": e.b.toTuple(),
                             "unprojectable": True})
                continue
            d, _t = _closest_on_segment_2d((px, py), pa, pb)
            if d > 25.0:
                continue
            on = _lerp_on_segment(e.a, e.b,
                                  self._project_to_lock_line(e.a, e.b - e.a,
                                                             px, py))
            dist = (on - eye).length()
            hit = None
            idx = self._pick_index()
            if getattr(idx, "tri_v0", None) is not None or getattr(idx, "own_spans", None):
                dv = (on - eye) / max(dist, 1e-12)
                hit = self._ray_hits(idx, eye, dv, idx.ent_vis,
                                     reduce_global=True)
            near.append({
                "a": [round(v, 5) for v in e.a.toTuple()],
                "b": [round(v, 5) for v in e.b.toTuple()],
                "px_dist": round(d, 2),
                "context": getattr(e, "context", None),
                "in_group": bool(getattr(e, "in_group", False)),
                "clip": [bool(getattr(e, "clip_a", False)),
                         bool(getattr(e, "clip_b", False))],
                "layer": getattr(e, "layer", None),
                "hidden": bool(getattr(e, "hidden", False)),
                "visible": (self.scene.entity_visible(e)
                            if hasattr(e, "faces") else None),
                "occluded": bool(self._is_occluded(on)),
                "eye_dist": round(dist, 5),
                "nearest_hit": (None if hit is None or hit == float("inf")
                                else round(float(hit), 5)),
            })
        if not near and err is None:
            return
        self._snap_debug_t = now
        cam = self.camera
        eg = self.scene.edit_group
        rec = {
            "t": time.strftime("%H:%M:%S"),
            "kind": snap.kind,
            "cursor": [px, py],
            "size": [self.width(), self.height()],
            "dpr": self.devicePixelRatioF(),
            "camera": {"persp": cam.perspective, "yaw": round(cam.yaw, 4),
                       "pitch": round(cam.pitch, 4),
                       "dist": round(cam.distance, 4),
                       "target": [round(v, 4) for v in cam.target.toTuple()]},
            "style": getattr(self._effective_style(), "face_mode", None),
            "tool": type(self.active_tool).__name__,
            "edit_group": (None if eg is None else
                           [getattr(eg, "name", None),
                            bool(getattr(eg, "is_instance", lambda: False)())]),
            "thresholds": [self.snap_threshold_px, self.edge_snap_threshold_px],
            "loose_edges": len(self.scene.edges),
            "snap_scene_edges": len(scene_edges),
            "error": err,
            "near": near,
        }
        try:
            from core.paths import user_log_dir
            path = user_log_dir() / "ingetrazo-snap-debug.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _snap_candidate(self, px: float, py: float):
        """``(world, points_only)``: the cursor's point on the work plane,
        or — when the ray only grazes that plane and no face is under the
        cursor — a stand-in on the plane facing the camera through its
        target, with ``points_only`` set: the snap may still land on a
        corner, a midpoint or an edge there, but nothing that would keep
        the stand-in itself. With the camera low over the ground, a corner
        with nothing behind it gave no point and so no snap at all, though
        the cursor sat right on it (measured 2026-10-06: 14 of 304 corners
        of a plain box at 12 deg of pitch)."""
        world = self._world_from_pixel(px, py)
        if world is not None:
            return world, False
        origin, direction = self._pixel_to_ray(px, py)
        if origin is None or direction is None:
            return None, False
        cam = self.camera
        fwd = cam.target - cam.eye()
        if fwd.length() < 1e-9:
            return None, False
        fwd = fwd.normalized()
        denom = QVector3D.dotProduct(direction, fwd)
        if denom < 1e-6:
            return None, False
        t = QVector3D.dotProduct(cam.target - origin, fwd) / denom
        if t < 0:
            return None, False
        return origin + direction * t, True

