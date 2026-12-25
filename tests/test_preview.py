"""Tests T9 : preview 3D (rendu headless) + rechargement de bundle + CLI."""

from pathlib import Path

import numpy as np

from rsb.cli import build_parser
from rsb.config import SurfaceKind
from rsb.ir.bundle import load_bundle, write_bundle
from rsb.ir.types import Barriers, Centerline, StageBundle


def _bundle() -> StageBundle:
    n = 40
    xy = np.column_stack([np.linspace(2000.0, 2078.0, n), np.linspace(1050.0, 1030.0, n)])
    dist = np.concatenate([[0.0], np.cumsum(np.hypot(*np.diff(xy, axis=0).T))])
    cl = Centerline(crs="EPSG:2056", xy=xy, distance_m=dist, heading_rad=np.zeros(n))
    cl.z = np.linspace(460.0, 470.0, n)
    cl.camber_rad = np.linspace(-0.03, 0.03, n)
    cl.width_m = np.full(n, 6.0)
    cl.surface = [SurfaceKind.TARMAC] * 20 + [SurfaceKind.GRAVEL] * 20
    b = Barriers(crs="EPSG:2056", left_xy=xy.copy(), right_xy=xy.copy(), left_z=cl.z, right_z=cl.z)
    return StageBundle(
        name="demo",
        crs="EPSG:2056",
        centerline=cl,
        barriers=b,
        metadata={"title": "Démo", "direction": "A → B"},
    )


def test_render_preview_cree_png(tmp_path: Path) -> None:
    from validate.preview3d import render_preview

    out = render_preview(_bundle(), tmp_path / "preview.png")
    assert out.exists()
    assert out.stat().st_size > 5000  # PNG non trivial


def test_render_detail_cree_png(tmp_path: Path) -> None:
    from validate.preview3d import render_detail

    out = render_detail(_bundle(), tmp_path / "detail.png")
    assert out.exists()
    assert out.stat().st_size > 5000


def test_load_bundle_roundtrip(tmp_path: Path) -> None:
    bundle = _bundle()
    write_bundle(bundle, tmp_path)
    reloaded = load_bundle(tmp_path)
    assert reloaded.name == "demo"
    assert reloaded.crs == "EPSG:2056"
    cl0, cl1 = bundle.centerline, reloaded.centerline
    assert np.allclose(cl0.xy, cl1.xy)
    assert cl1.z is not None and np.allclose(cl0.z, cl1.z)
    assert cl1.camber_rad is not None and np.allclose(cl0.camber_rad, cl1.camber_rad)
    assert cl1.surface == cl0.surface
    assert reloaded.barriers is not None


def test_preview_depuis_bundle_rechargee(tmp_path: Path) -> None:
    from validate.preview3d import render_preview

    write_bundle(_bundle(), tmp_path)
    reloaded = load_bundle(tmp_path)
    out = render_preview(reloaded, tmp_path / "p.png")
    assert out.exists()


def test_cli_parser() -> None:
    parser = build_parser()
    args = parser.parse_args(["build", "stages/x/stage.toml", "--dem-res", "2.0"])
    assert args.command == "build"
    assert args.dem_res == 2.0
    args2 = parser.parse_args(["preview", "outputs/demo"])
    assert args2.command == "preview"
    args3 = parser.parse_args(["detail", "outputs/demo"])
    assert args3.command == "detail"


def test_images_ac_au_trait_et_minimap_a_la_racine(tmp_path: object) -> None:
    # images de menu et minimap : bonnes tailles, map.png à la racine de la piste
    # (là où AC la lit), et un tracé réellement dessiné (pas une image vide).
    from pathlib import Path

    import numpy as np
    from matplotlib import image as mpimg
    from validate.preview3d import render_ac_images

    from rsb.export.ac_track import build_ac_track, write_ac_folder
    from rsb.ir.types import Centerline
    from rsb.providers.dem import DEMRaster

    n = 300
    t = np.linspace(0.0, 1.0, n)
    # du sud-ouest vers le nord-est, avec des virages
    xy = np.column_stack([2000.0 + 3000.0 * t, 1000.0 + 800.0 * t + 60.0 * np.sin(20.0 * t)])
    dist = np.concatenate([[0.0], np.cumsum(np.hypot(*np.diff(xy, axis=0).T))])
    heading = np.arctan2(np.gradient(xy[:, 1]), np.gradient(xy[:, 0]))
    cl = Centerline(crs="EPSG:2056", xy=xy, distance_m=dist, heading_rad=heading)
    dem = DEMRaster.from_plane(origin=(1900.0, 2000.0), res=10.0, shape=(140, 330))
    cl.z = dem.sample(cl.xy)
    track = build_ac_track(cl, dem, "img-demo", default_width=5.0)
    root, proj = write_ac_folder(track, Path(str(tmp_path)), float(dist[-1]))
    render_ac_images(track, root, proj)

    assert not (root / "data" / "map.png").exists()
    minimap = mpimg.imread(root / "map.png")
    assert minimap.shape[1] == int(proj["WIDTH"]) and minimap.shape[0] == int(proj["HEIGHT"])
    assert mpimg.imread(root / "ui" / "preview.png").shape[:2] == (200, 355)
    outline = mpimg.imread(root / "ui" / "outline.png")
    assert outline.shape[:2] == (192, 365)
    # tracé au trait : une petite part de pixels opaques, pas une tache ni du vide
    for img in (minimap, outline):
        opaque = float((img[:, :, 3] > 0.5).mean())
        assert 0.001 < opaque < 0.2
    # nord en haut : le tracé monte vers le nord-est, donc les pixels de gauche
    # (ouest, sud) sont plus bas dans l'image que ceux de droite (est, nord).
    for img in (minimap, outline):
        rows, cols = np.where(img[:, :, 3] > 0.5)
        left = rows[cols < np.percentile(cols, 25)].mean()
        right = rows[cols > np.percentile(cols, 75)].mean()
        assert left > right
