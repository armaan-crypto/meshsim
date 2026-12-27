"""Terrain from a heightmap, point cloud or terrain mesh.

This is the hook for real-world data: a DEM/heightmap exported as .npy, .csv
or a grayscale image, or a scanned surface exported as STL/OBJ/PLY.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from .._bullet import p
from ..mesh import load_mesh
from .base import (
    IDENTITY,
    SURFACE_RGBA,
    Environment,
    Param,
    SpawnFrame,
    require_non_negative,
    require_positive,
    set_surface,
)

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}
# A few distant scan points can otherwise allocate an enormous dense grid.
MAX_POINT_CELLS = 4_000_000


def load_heightmap(source) -> np.ndarray:
    """Load a 2D height grid.

    Accepts a 2D array, a ``.npy`` file, a ``.csv``/``.txt`` grid of numbers,
    or a grayscale image (pixel values are normalized to 0..1, so set
    ``height_scale`` to the real height range). Row index maps to +Y and
    column index to +X.
    """
    if isinstance(source, np.ndarray):
        data = source
    else:
        path = Path(source)
        if not path.exists():
            raise FileNotFoundError(f"Heightmap not found: {path}")
        suffix = path.suffix.lower()
        if suffix == ".npy":
            data = np.load(path)
        elif suffix in (".csv", ".txt"):
            data = np.loadtxt(path, delimiter="," if suffix == ".csv" else None)
        elif suffix in IMAGE_SUFFIXES:
            from PIL import Image

            with Image.open(path) as img:
                gray = np.asarray(img.convert("F"), dtype=float)
            span = gray.max() - gray.min()
            data = (gray - gray.min()) / span if span > 0 else np.zeros_like(gray)
            data = data[::-1]  # image row 0 is the top (+Y edge)
        else:
            raise ValueError(f"Unsupported heightmap format '{suffix}'")
    data = np.asarray(data, dtype=float)
    if data.ndim != 2 or min(data.shape) < 2:
        raise ValueError(f"Heightmap must be a 2D grid of at least 2x2, got shape {data.shape}")
    if not np.all(np.isfinite(data)):
        raise ValueError("Heightmap contains NaN or infinite values")
    return data


def _load_points(path: Path) -> np.ndarray:
    if not path.is_file():
        raise FileNotFoundError(f"Point cloud not found: {path}")
    suffix = path.suffix.lower()
    if suffix in (".xyz", ".txt", ".csv"):
        return np.loadtxt(path, delimiter="," if suffix == ".csv" else None, ndmin=2)
    if suffix == ".ply":
        import trimesh

        cloud = trimesh.load(path, process=False)
        if not isinstance(cloud, trimesh.points.PointCloud):
            raise ValueError("Expected a point-only PLY file. Use 'mesh' for a triangulated surface.")
        return cloud.vertices
    raise ValueError(f"Unsupported point cloud format '{suffix}'")


def heightmap_from_points(points, cell_size: float, fill: str = "nearest") -> np.ndarray:
    """Bin (N, 3) XYZ samples onto a regular grid with spacing ``cell_size`` in meters.

    Sample (row 0, column 0) is at the minimum Y and X. Each point goes to
    its closest grid site, keeping the largest Z. Empty sites copy the height
    of the nearest occupied site. As for a heightmap, rows run along +Y.
    """
    if fill != "nearest":
        raise ValueError("Point cloud fill must be 'nearest'")
    if not np.isfinite(cell_size) or cell_size <= 0:
        raise ValueError("cell_size must be finite and positive")
    data = np.asarray(points, dtype=float)
    if data.ndim != 2 or data.shape[1] != 3 or not len(data) or not np.isfinite(data).all():
        raise ValueError("Expected a non-empty (N, 3) array of finite XYZ points")

    xy = data[:, :2]
    with np.errstate(over="ignore"):
        indices = np.floor((xy - xy.min(axis=0)) / cell_size + 0.5)
        cols, rows = indices.max(axis=0) + 1
        if rows * cols > MAX_POINT_CELLS:
            raise ValueError(f"Point cloud exceeds {MAX_POINT_CELLS} cells. Crop the scan or increase cell_size.")
    if min(rows, cols) < 2:
        raise ValueError("Point cloud must span at least a 2x2 grid. Try a smaller cell_size.")

    x, y = indices.astype(np.intp).T
    grid = np.full((int(rows), int(cols)), -np.inf)
    np.maximum.at(grid, (y, x), data[:, 2])
    missing = np.isneginf(grid)
    if missing.any():
        from scipy.ndimage import distance_transform_edt

        nearest = distance_transform_edt(missing, return_distances=False, return_indices=True)
        grid = grid[tuple(nearest)]
    return grid


class Terrain(Environment):
    name = "terrain"
    description = "Static terrain from a heightmap, point cloud or terrain mesh (set exactly one)."
    params = {
        "heightmap": Param(None, "Heightmap: path (.npy, .csv, .txt, image) or a 2D array"),
        "points": Param(None, "XYZ points: path (.xyz, .txt, .csv, point-only .ply) or an (N, 3) array"),
        "cell_size": Param(1.0, "Heightmap or point cloud grid spacing, m"),
        "height_scale": Param(1.0, "Multiplier applied to heightmap values or point heights to get meters"),
        "mesh": Param(None, "Terrain mesh path (.stl, .obj, .ply), used as a static triangle mesh"),
        "mesh_scale": Param(1.0, "Multiplier applied to terrain mesh coordinates to get meters"),
        "center": Param(True, "Shift the terrain mesh so its XY bounding-box center is at the origin"),
        "friction": Param(1.0, "Terrain friction (multiplied with the object's friction)"),
        "restitution": Param(1.0, "Terrain restitution (multiplied with the object's restitution)"),
        "spawn_x": Param(0.0, "X of the starting point, m"),
        "spawn_y": Param(0.0, "Y of the starting point, m"),
        "spawn_height": Param(0.05, "Gap between the object's lowest point and the terrain below the spawn point, m"),
    }

    def validate(self) -> None:
        if sum(value is not None for value in (self.heightmap, self.points, self.mesh)) != 1:
            raise ValueError("terrain: set exactly one of 'heightmap', 'points' or 'mesh'")
        require_positive(self, "cell_size", "mesh_scale")
        require_non_negative(self, "friction", "restitution", "spawn_height")
        if self.heightmap is not None:
            self._heights = load_heightmap(self.heightmap) * float(self.height_scale)
        elif self.points is not None:
            points = _load_points(Path(self.points)) if isinstance(self.points, (str, Path)) else self.points
            self._heights = heightmap_from_points(points, self.cell_size) * float(self.height_scale)

    def build(self, client) -> None:
        if self.mesh is None:
            body = self._build_heightfield(client)
        else:
            body = self._build_mesh(client)
        set_surface(client, body, self.friction, self.restitution)

    def _build_heightfield(self, client) -> int:
        heights = self._heights
        rows, cols = heights.shape
        collision = client.createCollisionShape(
            p.GEOM_HEIGHTFIELD,
            meshScale=[self.cell_size, self.cell_size, 1.0],
            heightfieldData=heights.flatten().tolist(),
            numHeightfieldRows=cols,
            numHeightfieldColumns=rows,
        )
        # Bullet centers the heightfield vertically on (min + max) / 2.
        z_offset = (heights.min() + heights.max()) / 2
        body = client.createMultiBody(
            baseMass=0, baseCollisionShapeIndex=collision, basePosition=[0, 0, z_offset]
        )
        client.changeVisualShape(body, -1, rgbaColor=SURFACE_RGBA)
        return body

    def _build_mesh(self, client) -> int:
        mesh = load_mesh(self.mesh, scale=float(self.mesh_scale))
        vertices = np.asarray(mesh.vertices, dtype=float)
        if self.center:
            center = (vertices.min(axis=0) + vertices.max(axis=0)) / 2
            vertices = vertices - np.array([center[0], center[1], 0.0])
        indices = np.asarray(mesh.faces, dtype=int).flatten().tolist()
        collision = client.createCollisionShape(
            p.GEOM_MESH,
            vertices=vertices.tolist(),
            indices=indices,
            flags=p.GEOM_FORCE_CONCAVE_TRIMESH,
        )
        visual = client.createVisualShape(
            p.GEOM_MESH, vertices=vertices.tolist(), indices=indices, rgbaColor=SURFACE_RGBA
        )
        return client.createMultiBody(baseMass=0, baseCollisionShapeIndex=collision, baseVisualShapeIndex=visual)

    def surface_height(self, client, x: float, y: float) -> float:
        """Height of the terrain at (x, y), found by casting a ray downward."""
        hit = client.rayTest([x, y, 1e4], [x, y, -1e4])[0]
        if hit[0] < 0:
            raise ValueError(f"terrain: no terrain under the spawn point ({x}, {y})")
        return float(hit[3][2])

    def spawn_frame(self, client) -> SpawnFrame:
        x, y = float(self.spawn_x), float(self.spawn_y)
        z = self.surface_height(client, x, y)
        return SpawnFrame(origin=np.array([x, y, z]), orientation=IDENTITY.copy(), gap=float(self.spawn_height))
