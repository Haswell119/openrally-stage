"""Export « prêt pour Assetto Corsa » SANS Blender.

À partir de l'IR (centerline drapée + MNT), génère la **géométrie AC** :

* ``1ROAD``  — ruban de route roulable (à la vraie largeur, profil lissé) ;
* ``1KERB``  — bordures/trottoirs surélevés dans les virages ;
* ``1WALL``  — barrières de sécurité, placées **d'après le MNT** là où le terrain
  s'effondre au bord de la route (dévers/ravin) ;
* ``1GRASS`` — terrain (corridor MNT) ;

plus les **objets logiques AC** (départ/arrivée point-à-point, pit, chrono) et les
**métadonnées** (surfaces.ini, ui_track.json, map.png). Sortie : un FBX importable
dans **ksEditor** (SDK Kunos) + un OBJ multi-objets de secours.

Convention : coordonnées **locales** (origine soustraite). Axe AC = **Y up**
(voir ``to_ac_xyz``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from rsb.config import SurfaceKind
from rsb.geo.drape import drape_z, smooth_along_track
from rsb.ir.types import Centerline
from rsb.providers.dem import DEMRaster

FloatArray = NDArray[np.floating[Any]]
IntArray = NDArray[np.integer[Any]]

WALL_HEIGHT_M = 0.9
KERB_WIDTH_M = 0.45
KERB_HEIGHT_M = 0.10
WALL_DROP_THRESHOLD_M = 1.2  # chute du terrain au bord → barrière
WALL_PROBE_M = 3.0  # distance au-delà du bord où l'on sonde le MNT
KERB_MAX_RADIUS_M = 40.0  # bordures dans les virages plus serrés que ça
START_INSET_M = 25.0  # ligne de départ en retrait du début du ruban (élan)
FINISH_INSET_M = 40.0  # ligne d'arrivée en retrait de la fin du ruban (dégagement)
SPAWN_BEFORE_START_M = 6.0  # la voiture apparaît juste avant la ligne de départ

# surface de la config → nom d'objet physique AC (clé de surfaces.ini)
_ROAD_MESH_NAME: dict[SurfaceKind, str] = {
    SurfaceKind.TARMAC: "1ROAD",
    SurfaceKind.GRAVEL: "1GRAVEL",
    SurfaceKind.SNOW: "1SNOW",
    SurfaceKind.SAND: "1SAND",
}
ROAD_MESH_NAMES = frozenset(_ROAD_MESH_NAME.values())


@dataclass
class NamedMesh:
    """Un objet nommé (convention AC) : sommets locaux (E, N, Z) + triangles."""

    name: str
    vertices: FloatArray  # (V, 3) local E, N, Z
    faces: IntArray  # (F, 3)


@dataclass
class AcObject:
    """Objet logique AC (empty) : nom + position locale (E, N, Z).

    ``heading_rad`` (cap de la route, optionnel) oriente l'objet dans le KN5 —
    utile pour le spawn (``AC_START_0`` / ``AC_PIT_0``) afin que la voiture
    apparaisse tournée vers l'aval de la spéciale, et non en travers.
    """

    name: str
    pos: tuple[float, float, float]
    heading_rad: float | None = None


@dataclass
class AcTrack:
    """Ensemble prêt pour l'export AC."""

    name: str
    origin: tuple[float, float, float]  # E0, N0, Z0 (pour recaler en LV95)
    meshes: list[NamedMesh] = field(default_factory=list)
    objects: list[AcObject] = field(default_factory=list)


# --------------------------------------------------------------------- helpers
def _left_units(heading: FloatArray) -> FloatArray:
    h = np.asarray(heading, dtype=np.float64)
    return np.column_stack([-np.sin(h), np.cos(h)])


def _radius_m(heading: FloatArray, dist: FloatArray) -> FloatArray:
    theta = np.unwrap(np.asarray(heading, dtype=np.float64))
    kappa = np.abs(np.gradient(theta, np.asarray(dist, dtype=np.float64)))
    return 1.0 / np.maximum(kappa, 1e-6)


def _ribbon(left: FloatArray, right: FloatArray) -> tuple[FloatArray, IntArray]:
    """Triangule un ruban entre deux polylignes 3D de même longueur."""
    n = len(left)
    verts = np.vstack([left, right])
    faces: list[tuple[int, int, int]] = []
    for i in range(n - 1):
        li, ri, li1, ri1 = i, n + i, i + 1, n + i + 1
        faces.append((li, ri, ri1))
        faces.append((li, ri1, li1))
    return verts, np.asarray(faces, dtype=np.int64).reshape(-1, 3)


def _runs(mask: NDArray[np.bool_]) -> list[tuple[int, int]]:
    """Segments contigus [start, end) où ``mask`` est vrai (au moins 2 stations)."""
    runs: list[tuple[int, int]] = []
    i, n = 0, len(mask)
    while i < n:
        if mask[i]:
            j = i
            while j < n and mask[j]:
                j += 1
            if j - i >= 2:
                runs.append((i, j))
            i = j
        else:
            i += 1
    return runs


# ----------------------------------------------------------------- geometry
def build_road(cl: Centerline, road_z: FloatArray, half_width: FloatArray) -> NamedMesh:
    """Ruban de route roulable (profil lissé, section plane à la hauteur d'axe)."""
    left_u = _left_units(cl.heading_rad)
    hw = half_width.reshape(-1, 1)
    left = np.column_stack([cl.xy + hw * left_u, road_z])
    right = np.column_stack([cl.xy - hw * left_u, road_z])
    verts, faces = _ribbon(left, right)
    return NamedMesh("1ROAD", verts, faces)


def build_roads(cl: Centerline, road_z: FloatArray, half_width: FloatArray) -> list[NamedMesh]:
    """Ruban de route découpé par surface : ``1ROAD`` (goudron), ``1GRAVEL``…

    Sans ``cl.surface`` (ou tout en goudron), un seul objet ``1ROAD``. Sinon un
    objet par type de surface ; chaque tronçon partage sa station de jonction
    avec le suivant, donc pas de trou entre deux surfaces.
    """
    if cl.surface is None or all(k == SurfaceKind.TARMAC for k in cl.surface):
        return [build_road(cl, road_z, half_width)]
    left_u = _left_units(cl.heading_rad)
    hw = half_width.reshape(-1, 1)
    left = np.column_stack([cl.xy + hw * left_u, road_z])
    right = np.column_stack([cl.xy - hw * left_u, road_z])
    parts: dict[str, list[tuple[FloatArray, IntArray]]] = {}
    n = len(cl)
    i = 0
    while i < n - 1:
        kind = cl.surface[i]
        j = i
        while j < n - 1 and cl.surface[j] == kind:
            j += 1
        # tronçon [i, j] : la station j appartient aussi au tronçon suivant
        verts, faces = _ribbon(left[i : j + 1], right[i : j + 1])
        parts.setdefault(_ROAD_MESH_NAME.get(kind, "1ROAD"), []).append((verts, faces))
        i = j
    meshes: list[NamedMesh] = []
    for name in sorted(parts, key=lambda k: (k != "1ROAD", k)):
        vs: list[FloatArray] = []
        fs: list[IntArray] = []
        offset = 0
        for verts, faces in parts[name]:
            vs.append(verts)
            fs.append(faces + offset)
            offset += len(verts)
        meshes.append(NamedMesh(name, np.vstack(vs), np.vstack(fs)))
    return meshes


def road_centerline(track: AcTrack) -> FloatArray:
    """Axe de la route (E, N locaux) reconstruit depuis les rubans, dans l'ordre de la spéciale.

    Chaque ruban est ``[bord gauche…, bord droit…]`` ; l'axe est la moyenne des
    deux bords. Quand la route est découpée par surface, les tronçons sont
    remis bout à bout par proximité de leurs extrémités.
    """
    pieces: list[FloatArray] = []
    for m in track.meshes:
        if m.name not in ROAD_MESH_NAMES:
            continue
        faces = np.asarray(m.faces, dtype=np.int64)
        v = np.asarray(m.vertices, dtype=np.float64)
        # un ruban de k stations occupe 2k sommets consécutifs ; on retrouve les
        # rubans d'un objet multi-tronçons par les sauts dans les indices de faces
        starts = [0]
        fmin = faces.min(axis=1)
        fmax = faces.max(axis=1)
        for q in range(1, len(faces)):
            if fmin[q] > fmax[:q].max():
                starts.append(int(fmin[q]))
        starts = sorted(set(starts)) + [len(v)]
        for a_, b_ in zip(starts[:-1], starts[1:], strict=True):
            k = (b_ - a_) // 2
            if k >= 2:
                pieces.append(0.5 * (v[a_ : a_ + k, :2] + v[a_ + k : b_, :2]))
    if not pieces:
        return np.asarray(track.meshes[0].vertices, dtype=np.float64)[:, :2]
    # chaînage : on part du tronçon contenant le point de départ, puis au plus proche
    spawn = next((o for o in track.objects if o.name == "AC_START_0"), None)
    ref = np.asarray(spawn.pos[:2]) if spawn is not None else pieces[0][0]
    order: list[FloatArray] = []
    rest = list(pieces)
    first = min(range(len(rest)), key=lambda q: float(np.min(np.hypot(*(rest[q] - ref).T))))
    order.append(rest.pop(first))
    while rest:
        tail = order[-1][-1]
        nxt = min(range(len(rest)), key=lambda q: float(np.hypot(*(rest[q][0] - tail))))
        order.append(rest.pop(nxt))
    return np.vstack(order)


def build_kerbs(cl: Centerline, road_z: FloatArray, half_width: FloatArray) -> NamedMesh | None:
    """Bordures/trottoirs surélevés le long des virages (rayon < seuil)."""
    radius = _radius_m(cl.heading_rad, cl.distance_m)
    corner = radius < KERB_MAX_RADIUS_M
    runs = _runs(corner)
    if not runs:
        return None
    left_u = _left_units(cl.heading_rad)
    all_v: list[FloatArray] = []
    all_f: list[IntArray] = []
    offset = 0
    for side in (+1, -1):  # bordure des deux côtés dans les virages
        for a, b in runs:
            sl = slice(a, b)
            hw = half_width[sl].reshape(-1, 1)
            inner = np.column_stack(
                [cl.xy[sl] + side * hw * left_u[sl], road_z[sl] + KERB_HEIGHT_M]
            )
            outer_xy = cl.xy[sl] + side * (hw + KERB_WIDTH_M) * left_u[sl]
            outer = np.column_stack([outer_xy, road_z[sl] + KERB_HEIGHT_M])
            # normale vers le HAUT des deux côtés : comme 1ROAD, le bord le plus
            # « à gauche » (+left_u) passe en premier au ruban — sinon le côté
            # droit est retourné vers le bas et éliminé par le back-face culling.
            hi, lo = (outer, inner) if side > 0 else (inner, outer)
            v, f = _ribbon(hi, lo)
            all_v.append(v)
            all_f.append(f + offset)
            offset += len(v)
    if not all_v:
        return None
    return NamedMesh("1KERB", np.vstack(all_v), np.vstack(all_f))


def detect_wall_sides(
    cl: Centerline, dem: DEMRaster, road_z: FloatArray, half_width: FloatArray
) -> tuple[NDArray[np.bool_], NDArray[np.bool_]]:
    """Marque, par station, les côtés où poser une barrière : terrain qui plonge
    de plus de ``WALL_DROP_THRESHOLD_M`` juste au-delà du bord de route."""
    left_u = _left_units(cl.heading_rad)
    probe = (half_width + WALL_PROBE_M).reshape(-1, 1)
    left_pts = cl.xy + probe * left_u
    right_pts = cl.xy - probe * left_u
    zl = drape_z(dem, left_pts, cl.crs)
    zr = drape_z(dem, right_pts, cl.crs)
    left_drop = (road_z - zl) > WALL_DROP_THRESHOLD_M
    right_drop = (road_z - zr) > WALL_DROP_THRESHOLD_M
    return left_drop, right_drop


def build_walls(
    cl: Centerline,
    road_z: FloatArray,
    half_width: FloatArray,
    left_flag: NDArray[np.bool_],
    right_flag: NDArray[np.bool_],
) -> NamedMesh | None:
    """Barrières verticales le long des segments marqués (guardrail ~0,9 m)."""
    left_u = _left_units(cl.heading_rad)
    all_v: list[FloatArray] = []
    all_f: list[IntArray] = []
    offset = 0
    for side, flag in ((+1, left_flag), (-1, right_flag)):
        for a, b in _runs(flag):
            sl = slice(a, b)
            hw = (half_width[sl] + 0.3).reshape(-1, 1)
            base_xy = cl.xy[sl] + side * hw * left_u[sl]
            bottom = np.column_stack([base_xy, road_z[sl]])
            top = np.column_stack([base_xy, road_z[sl] + WALL_HEIGHT_M])
            v, f = _ribbon(bottom, top)
            # double face (visible des deux côtés — glissière vue depuis la route)
            f = np.vstack([f, f[:, ::-1]])
            all_v.append(v)
            all_f.append(f + offset)
            offset += len(v)
    if not all_v:
        return None
    return NamedMesh("1WALL", np.vstack(all_v), np.vstack(all_f))


def _station_at(distance_m: FloatArray, target_m: float) -> int:
    """Indice de la station la plus proche de l'abscisse ``target_m``."""
    return int(np.argmin(np.abs(distance_m - target_m)))


def gate_stations(cl: Centerline) -> tuple[int, int, int]:
    """Stations (point de départ voiture, ligne de départ, ligne d'arrivée).

    Les lignes sont en retrait des extrémités du ruban : la voiture a de la
    route derrière elle au départ et de quoi freiner après l'arrivée. Sur un
    tracé très court, les retraits sont réduits au cinquième de la longueur.
    """
    dist = cl.distance_m - cl.distance_m[0]
    total = float(dist[-1])
    start_m = min(START_INSET_M, total / 5.0)
    finish_m = total - min(FINISH_INSET_M, total / 5.0)
    i_start = _station_at(dist, start_m)
    i_finish = max(i_start + 1, _station_at(dist, finish_m))
    i_spawn = _station_at(dist, max(0.0, start_m - SPAWN_BEFORE_START_M))
    return i_spawn, i_start, min(i_finish, len(cl) - 1)


def ac_objects(cl: Centerline, road_z: FloatArray, half_width: FloatArray) -> list[AcObject]:
    """Objets logiques AC : portes départ/arrivée (point-à-point), pit, chrono."""
    left_u = _left_units(cl.heading_rad)
    i_spawn, i_start, i_finish = gate_stations(cl)
    mid = (i_start + i_finish) // 2

    def gate(i: int, prefix: str) -> list[AcObject]:
        hw = float(half_width[i]) + 1.0
        cx, cy = cl.xy[i]
        lx, ly = left_u[i]
        z = float(road_z[i])
        return [
            AcObject(f"{prefix}_L", (cx + hw * lx, cy + hw * ly, z)),
            AcObject(f"{prefix}_R", (cx - hw * lx, cy - hw * ly, z)),
        ]

    objs = gate(i_start, "AC_AB_START")
    objs += gate(i_finish, "AC_AB_FINISH")
    objs += gate(mid, "AC_TIME_0")
    # spawn : sur la route, quelques mètres avant la ligne, légèrement au-dessus,
    # orienté vers l'aval de la spéciale.
    start_heading = float(cl.heading_rad[i_spawn])
    spawn = (
        float(cl.xy[i_spawn, 0]),
        float(cl.xy[i_spawn, 1]),
        float(road_z[i_spawn]) + 0.20,
    )
    for name in ("AC_START_0", "AC_PIT_0", "AC_HOTLAP_START_0"):
        objs.append(AcObject(name, spawn, heading_rad=start_heading))
    return objs


def build_ac_track(
    cl: Centerline,
    dem: DEMRaster,
    name: str,
    *,
    default_width: float,
    terrain: NamedMesh | None = None,
    smooth_window_m: float = 10.0,
) -> AcTrack:
    """Assemble la géométrie AC depuis une centerline drapée + le MNT."""
    z_raw = cl.require_z()
    road_z = smooth_along_track(z_raw, cl.distance_m, smooth_window_m)
    width = cl.width_m if cl.width_m is not None else np.full(len(cl), default_width)
    half_width = np.asarray(width, dtype=np.float64) / 2.0

    e0 = float(cl.xy[:, 0].min())
    n0 = float(cl.xy[:, 1].min())
    z0 = float(np.nanmin(road_z))
    origin = (e0, n0, z0)

    meshes: list[NamedMesh] = build_roads(cl, road_z, half_width)
    kerbs = build_kerbs(cl, road_z, half_width)
    if kerbs is not None:
        meshes.append(kerbs)
    lflag, rflag = detect_wall_sides(cl, dem, road_z, half_width)
    walls = build_walls(cl, road_z, half_width, lflag, rflag)
    if walls is not None:
        meshes.append(walls)
    if terrain is not None:
        meshes.append(NamedMesh("1GRASS", terrain.vertices, terrain.faces))

    objs = ac_objects(cl, road_z, half_width)

    # localise tout (origine soustraite)
    local_meshes = [NamedMesh(m.name, m.vertices - np.array([e0, n0, z0]), m.faces) for m in meshes]
    local_objs = [
        AcObject(o.name, (o.pos[0] - e0, o.pos[1] - n0, o.pos[2] - z0), o.heading_rad) for o in objs
    ]
    return AcTrack(name=name, origin=origin, meshes=local_meshes, objects=local_objs)


# ------------------------------------------------------------------ axe AC
def to_ac_xyz(v: FloatArray) -> tuple[float, float, float]:
    """(E, N, Z_local) → axe Assetto Corsa (Y up) : X = E, Y = altitude, Z = -N."""
    return (float(v[0]), float(v[2]), -float(v[1]))


# ------------------------------------------------------------------ writers
def write_obj(track: AcTrack) -> str:
    """OBJ multi-objets (un ``o <nom AC>`` par mesh), en axe AC."""
    lines = [f"# rally-stage-builder AC track: {track.name}"]
    voff = 1
    for m in track.meshes:
        lines.append(f"o {m.name}")
        for v in m.vertices:
            x, y, z = to_ac_xyz(v)
            lines.append(f"v {x:.4f} {y:.4f} {z:.4f}")
        for f in m.faces:
            lines.append(f"f {int(f[0]) + voff} {int(f[1]) + voff} {int(f[2]) + voff}")
        voff += len(m.vertices)
    return "\n".join(lines) + "\n"


def _face_normals_uv(verts_ac: FloatArray, faces: IntArray) -> tuple[list[float], list[float]]:
    """Normales (ByPolygonVertex) et UV planaires (X,Z) pour un mesh en axe AC."""
    normals: list[float] = []
    uvs: list[float] = []
    for f in faces:
        a, b, c = verts_ac[f[0]], verts_ac[f[1]], verts_ac[f[2]]
        n = np.cross(b - a, c - a)
        norm = float(np.linalg.norm(n))
        n = n / norm if norm > 1e-9 else np.array([0.0, 1.0, 0.0])
        for idx in (f[0], f[1], f[2]):
            normals.extend([float(n[0]), float(n[1]), float(n[2])])
            v = verts_ac[idx]
            uvs.extend([float(v[0]) / 4.0, float(v[2]) / 4.0])  # 1 UV = 4 m
    return normals, uvs


def _fmt_floats(vals: list[float] | FloatArray) -> str:
    return ",".join(f"{float(v):.5f}" for v in np.asarray(vals).ravel())


def _geometry_block(gid: int, mesh: NamedMesh) -> str:
    verts_ac = np.array([to_ac_xyz(v) for v in mesh.vertices], dtype=np.float64)
    coords: list[float] = verts_ac.ravel().tolist()
    # PolygonVertexIndex : dernier indice de chaque triangle négativé (~k = -k-1)
    pvi: list[int] = []
    for f in mesh.faces:
        pvi.extend([int(f[0]), int(f[1]), -int(f[2]) - 1])
    normals, uvs = _face_normals_uv(verts_ac, mesh.faces)
    return f"""	Geometry: {gid}, "Geometry::{mesh.name}", "Mesh" {{
		Vertices: *{len(coords)} {{
			a: {_fmt_floats(coords)}
		}}
		PolygonVertexIndex: *{len(pvi)} {{
			a: {",".join(str(i) for i in pvi)}
		}}
		GeometryVersion: 124
		LayerElementNormal: 0 {{
			Version: 101
			Name: ""
			MappingInformationType: "ByPolygonVertex"
			ReferenceInformationType: "Direct"
			Normals: *{len(normals)} {{
				a: {_fmt_floats(normals)}
			}}
		}}
		LayerElementUV: 0 {{
			Version: 101
			Name: "UVMap"
			MappingInformationType: "ByPolygonVertex"
			ReferenceInformationType: "Direct"
			UV: *{len(uvs)} {{
				a: {_fmt_floats(uvs)}
			}}
		}}
		LayerElementMaterial: 0 {{
			Version: 101
			Name: ""
			MappingInformationType: "AllSame"
			ReferenceInformationType: "IndexToDirect"
			Materials: *1 {{
				a: 0
			}}
		}}
		Layer: 0 {{
			Version: 100
			LayerElement:  {{
				Type: "LayerElementNormal"
				TypedIndex: 0
			}}
			LayerElement:  {{
				Type: "LayerElementUV"
				TypedIndex: 0
			}}
			LayerElement:  {{
				Type: "LayerElementMaterial"
				TypedIndex: 0
			}}
		}}
	}}"""


def _model_block(mid: int, name: str, kind: str, pos: tuple[float, float, float] | None) -> str:
    trans = ""
    if pos is not None:
        trans = (
            '\n\t\t\tP: "Lcl Translation", "Lcl Translation", "", "A+",'
            f"{pos[0]:.5f},{pos[1]:.5f},{pos[2]:.5f}"
        )
    return f"""	Model: {mid}, "Model::{name}", "{kind}" {{
		Version: 232
		Properties70:  {{{trans}
		}}
		Shading: Y
		Culling: "CullingOff"
	}}"""


def write_fbx(track: AcTrack) -> str:
    """Sérialise la piste en FBX ASCII 7.4 (importable dans ksEditor).

    Meshes nommés (1ROAD/1KERB/1WALL/1GRASS) + objets AC (Null). Axe Y up, mètres,
    coordonnées locales. ⚠️ Selon la version de ksEditor, si la piste est 100× trop
    grande, réimporter à l'échelle 0.01.
    """
    gid = 1000000
    mid = 2000000
    objects: list[str] = []
    connections: list[str] = []
    n_geom = 0
    n_model = 0

    for mesh in track.meshes:
        g, m = gid, mid
        gid += 1
        mid += 1
        objects.append(_geometry_block(g, mesh))
        objects.append(_model_block(m, mesh.name, "Mesh", None))
        connections.append(f'\tC: "OO", {m}, 0')
        connections.append(f'\tC: "OO", {g}, {m}')
        n_geom += 1
        n_model += 1

    for obj in track.objects:
        m = mid
        mid += 1
        objects.append(_model_block(m, obj.name, "Null", to_ac_xyz(np.asarray(obj.pos))))
        connections.append(f'\tC: "OO", {m}, 0')
        n_model += 1

    header = f"""; FBX 7.4.0 project file
; Généré par rally-stage-builder — piste Assetto Corsa
; ----------------------------------------------------

FBXHeaderExtension:  {{
	FBXHeaderVersion: 1003
	FBXVersion: 7400
	Creator: "rally-stage-builder"
}}
GlobalSettings:  {{
	Version: 1000
	Properties70:  {{
		P: "UpAxis", "int", "Integer", "",1
		P: "UpAxisSign", "int", "Integer", "",1
		P: "FrontAxis", "int", "Integer", "",2
		P: "FrontAxisSign", "int", "Integer", "",1
		P: "CoordAxis", "int", "Integer", "",0
		P: "CoordAxisSign", "int", "Integer", "",1
		P: "UnitScaleFactor", "double", "Number", "",1
	}}
}}

Definitions:  {{
	Version: 100
	Count: {n_geom + n_model + 1}
	ObjectType: "GlobalSettings" {{ Count: 1 }}
	ObjectType: "Geometry" {{ Count: {n_geom} }}
	ObjectType: "Model" {{ Count: {n_model} }}
}}
"""
    objects_section = "Objects:  {\n" + "\n".join(objects) + "\n}\n"
    connections_section = "Connections:  {\n" + "\n".join(connections) + "\n}\n"
    return header + "\n" + objects_section + "\n" + connections_section


def _surface_block(
    index: int,
    key: str,
    friction: float,
    *,
    wav: str = "",
    wav_pitch: float = 0.0,
    dirt: float = 0.0,
    valid: bool = True,
    damping: float = 0.0,
    sin_height: float = 0.0,
    sin_length: float = 0.0,
    vibration_gain: float = 0.0,
    vibration_length: float = 0.0,
) -> str:
    """Un bloc ``[SURFACE_n]`` avec **toutes** les clés des pistes d'origine."""
    return (
        f"[SURFACE_{index}]\n"
        f"KEY={key}\n"
        f"FRICTION={friction:g}\n"
        f"DAMPING={damping:g}\n"
        f"WAV={wav}\n"
        f"WAV_PITCH={wav_pitch:g}\n"
        "FF_EFFECT=NULL\n"
        f"DIRT_ADDITIVE={dirt:g}\n"
        "BLACK_FLAG_TIME=0\n"
        f"IS_VALID_TRACK={int(valid)}\n"
        f"SIN_HEIGHT={sin_height:g}\n"
        f"SIN_LENGTH={sin_length:g}\n"
        "IS_PITLANE=0\n"
        f"VIBRATION_GAIN={vibration_gain:g}\n"
        f"VIBRATION_LENGTH={vibration_length:g}\n"
    )


def surfaces_ini() -> str:
    """surfaces.ini AC : goudron, herbe, bordure, terre, neige, sable.

    Même jeu de clés que les pistes livrées avec le jeu. ``WAV`` est vide sur le
    goudron (comme dans le jeu) ; la terre et le sable reprennent ``sand.wav``.
    """
    blocks = [
        _surface_block(0, "ROAD", 1.0),
        _surface_block(
            1,
            "GRASS",
            0.6,
            wav="grass.wav",
            dirt=1,
            valid=False,
            damping=0.1,
            sin_height=0.03,
            sin_length=0.5,
            vibration_gain=0.2,
            vibration_length=0.6,
        ),
        _surface_block(
            2,
            "KERB",
            0.92,
            wav="kerb.wav",
            wav_pitch=1.3,
            vibration_gain=1.0,
            vibration_length=1.5,
        ),
        _surface_block(
            3,
            "GRAVEL",
            0.78,
            wav="sand.wav",
            dirt=0.6,
            damping=0.05,
            sin_height=0.012,
            sin_length=1.6,
            vibration_gain=0.6,
            vibration_length=0.8,
        ),
        _surface_block(
            4,
            "SNOW",
            0.45,
            wav="sand.wav",
            dirt=0.2,
            damping=0.08,
            sin_height=0.01,
            sin_length=2.0,
            vibration_gain=0.3,
            vibration_length=1.0,
        ),
        _surface_block(
            5,
            "SAND",
            0.7,
            wav="sand.wav",
            dirt=1,
            damping=0.12,
            sin_height=0.02,
            sin_length=1.2,
            vibration_gain=0.5,
            vibration_length=0.8,
        ),
    ]
    return "; surfaces.ini : surfaces physiques Assetto Corsa (généré)\n" + "\n".join(blocks)


def ui_track_json(track: AcTrack, length_m: float) -> dict[str, Any]:
    """Métadonnées ui_track.json (content/tracks/<piste>/ui/)."""
    return {
        "name": track.name,
        "description": "Spéciale générée par rally-stage-builder (usage simulation personnel).",
        "tags": ["rally", "point to point"],
        "country": "Switzerland",
        "length": f"{length_m:.0f}",
        "pitboxes": "1",
        "run": "point to point",
        "author": "rally-stage-builder",
        "version": "0.1",
    }


def map_projection(track: AcTrack, max_size: int = 1600, margin: int = 20) -> dict[str, float]:
    """Projection minimap AC (map.ini) : coords monde AC (x=E, z=-N) → pixels.

    Convention du jeu (vérifiée sur les pistes d'origine, p. ex. Nordschleife :
    image de 1579 px, ``SCALE_FACTOR=3.9``) : ``SCALE_FACTOR`` est en **mètres
    par pixel** et ``pixel = (coord + OFFSET) / SCALE_FACTOR``, les ``OFFSET``
    étant en mètres. L'image garde les proportions du tracé.
    """
    axis = road_centerline(track)
    xs = axis[:, 0]
    zs = -axis[:, 1]
    xmin, xmax = float(xs.min()), float(xs.max())
    zmin, zmax = float(zs.min()), float(zs.max())
    span = max(xmax - xmin, zmax - zmin, 1.0)
    scale = max(1.0, span / (max_size - 2 * margin))  # mètres par pixel
    return {
        "WIDTH": float(np.ceil((xmax - xmin) / scale) + 2 * margin),
        "HEIGHT": float(np.ceil((zmax - zmin) / scale) + 2 * margin),
        "MARGIN": float(margin),
        "MAX_SIZE": float(max_size),
        "X_OFFSET": -xmin + margin * scale,
        "Z_OFFSET": -zmin + margin * scale,
        "SCALE_FACTOR": scale,
    }


def map_pixels(proj: dict[str, float], axis: FloatArray) -> FloatArray:
    """Pixels (colonne, ligne) de la minimap pour des points d'axe (E, N locaux)."""
    px = (axis[:, 0] + proj["X_OFFSET"]) / proj["SCALE_FACTOR"]
    py = (-axis[:, 1] + proj["Z_OFFSET"]) / proj["SCALE_FACTOR"]
    return np.column_stack([px, py])


def map_ini(proj: dict[str, float]) -> str:
    return (
        "[PARAMETERS]\n"
        f"WIDTH={int(proj['WIDTH'])}\n"
        f"HEIGHT={int(proj['HEIGHT'])}\n"
        f"MARGIN={int(proj['MARGIN'])}\n"
        f"SCALE_FACTOR={proj['SCALE_FACTOR']:.6f}\n"
        f"MAX_SIZE={int(proj['MAX_SIZE'])}\n"
        f"X_OFFSET={proj['X_OFFSET']:.4f}\n"
        f"Z_OFFSET={proj['Z_OFFSET']:.4f}\n"
        "DRAWING_SIZE=10\n"
    )


def models_ini(track: AcTrack) -> str:
    return f"[MODEL_0]\nFILE={track.name}.kn5\nPOSITION=0,0,0\nROTATION=0,0,0\n"


_README = """PISTE ASSETTO CORSA — {name}
Généré par rally-stage-builder (usage simulation personnel).

PRÊT À JOUER : ce dossier contient déjà le modèle compilé {name}.kn5
(route, bordures, barrières, terrain, avec matériaux/surfaces et objets AC).

  1. Copiez CE dossier ({name}/) dans <Assetto Corsa>/content/tracks/
  2. Lancez AC, choisissez la piste, mode Practice -> roulez.

Le .kn5 est écrit directement (sans Blender ni ksEditor). Textures unies par
surface (route sombre, herbe verte, bordure rouge, barrière grise) : pour un
rendu plus riche, réimportez le {name}.fbx dans ksEditor et assignez vos
propres shaders (facultatif). L'orientation du spawn suit le sens de la
spéciale ; si la voiture apparaît dos à la route, tournez simplement.

Pour un chrono de spéciale + pacenotes (voir STAGE_GUIDE.md) :
  - AI line : app AI en jeu -> conduire -> fast_lane.ai (dans ai/).
  - Pacenotes : CSP Copilot (auto depuis l'AI line).

Attribution obligatoire : (c) OpenStreetMap contributors (ODbL) ;
Source : swisstopo (swissALTI3D). Ne redistribuez pas la trace rally-maps.
"""


def write_ac_folder(
    track: AcTrack, ac_root: str | Path, length_m: float
) -> tuple[Path, dict[str, float]]:
    """Écrit un dossier piste **prêt à copier dans `content/tracks/`**.

    Structure AC : ``<track_id>/{track.fbx, track.obj, models.ini, README, data/
    (surfaces.ini, map.ini), ai/, ui/(ui_track.json)}``. Les images
    (ui/preview.png, ui/outline.png, map.png à la racine) sont rendues séparément.
    Retourne ``(dossier_piste, projection_minimap)``.
    """
    import json

    root = Path(ac_root) / track.name
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "ai").mkdir(parents=True, exist_ok=True)  # AC lit <piste>/ai/fast_lane.ai
    (root / "ui").mkdir(parents=True, exist_ok=True)

    from rsb.export.kn5 import write_kn5

    (root / f"{track.name}.kn5").write_bytes(write_kn5(track))
    (root / f"{track.name}.fbx").write_text(write_fbx(track), encoding="utf-8")
    (root / "track.obj").write_text(write_obj(track), encoding="utf-8")
    (root / "models.ini").write_text(models_ini(track), encoding="utf-8")
    (root / "README_IMPORT.txt").write_text(_README.format(name=track.name), encoding="utf-8")

    (root / "data" / "surfaces.ini").write_text(surfaces_ini(), encoding="utf-8")
    proj = map_projection(track)
    (root / "data" / "map.ini").write_text(map_ini(proj), encoding="utf-8")
    (root / "ai" / "LISEZ-MOI.txt").write_text(
        "fast_lane.ai à générer EN JEU (app AI, voir STAGE_GUIDE.md §5).\n", encoding="utf-8"
    )

    (root / "ui" / "ui_track.json").write_text(
        json.dumps(ui_track_json(track, length_m), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (root / "ac_objects.json").write_text(
        json.dumps(
            {
                "origin_lv95": {"E": track.origin[0], "N": track.origin[1], "Z": track.origin[2]},
                "objects": [
                    {"name": o.name, "ac_xyz": to_ac_xyz(np.asarray(o.pos))} for o in track.objects
                ],
                "meshes": [
                    {"name": m.name, "vertices": len(m.vertices), "faces": len(m.faces)}
                    for m in track.meshes
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return root, proj
