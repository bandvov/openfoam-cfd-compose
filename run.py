#!/usr/bin/env python3
"""
Generate and run a basic external-aerodynamics OpenFOAM case.

Coordinate convention:
  X = freestream / aircraft longitudinal axis
  Y = spanwise
  Z = up

Input geometry must be STL in metres, approximately aligned with +X flow.
The script recentres it around its bounding-box centre.
"""

from __future__ import annotations

import math
import re
import os
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import trimesh

ROOT = Path("/workspace")
RESULTS = ROOT / "results"
CASE_NAME = os.getenv("CASE_NAME", "aircraft")
CASE = RESULTS / CASE_NAME
GEOMETRY = Path(os.getenv("GEOMETRY", str(ROOT / "geometry/model2.stl")))

U_INF = float(os.getenv("SPEED", "30"))
RHO = float(os.getenv("AIR_DENSITY", "1.225"))
NU = float(os.getenv("KINEMATIC_VISCOSITY", "1.5e-5"))


def env(name: str, default: str) -> str:
    """os.getenv that also treats an empty value (as passed by Compose) as unset."""
    value = os.getenv(name)
    return default if value is None or value.strip() == "" else value.strip()


# Reference chord (m) and area (m^2) for force coefficients. "auto" computes the
# mean chord and planform area from the STL (after unit scaling, before pitching).
CHORD_RAW = env("CHORD", "auto").lower()
AREA_RAW = env("WING_AREA", "auto").lower()
CHORD = 0.0 if CHORD_RAW == "auto" else float(CHORD_RAW)
AREA = 0.0 if AREA_RAW == "auto" else float(AREA_RAW)

# Angle of attack in degrees, positive nose-up. The geometry is pitched about
# its centre; the free stream always runs along +X.
ANGLE_OF_ATTACK = float(env("ANGLE_OF_ATTACK", "0"))
TI = float(os.getenv("TURBULENCE_INTENSITY", "0.01"))
MAX_ITER = int(os.getenv("MAX_ITER", "3000"))
# Units of the STL file. MODEL_UNITS picks the factor that converts them to
# metres; MESH_SCALE (if set) overrides it with an explicit factor.
UNIT_TO_METRES = {
    "m": 1.0, "meter": 1.0, "metre": 1.0, "meters": 1.0, "metres": 1.0,
    "mm": 1e-3, "millimeter": 1e-3, "millimetre": 1e-3,
    "millimeters": 1e-3, "millimetres": 1e-3,
    "cm": 1e-2, "centimeter": 1e-2, "centimetre": 1e-2,
    "in": 0.0254, "inch": 0.0254, "inches": 0.0254,
    "ft": 0.3048, "foot": 0.3048, "feet": 0.3048,
}
MODEL_UNITS = os.getenv("MODEL_UNITS", "mm").strip().lower() or "m"
if MODEL_UNITS not in UNIT_TO_METRES:
    raise SystemExit(
        f"ERROR: unknown MODEL_UNITS '{MODEL_UNITS}'. "
        f"Use one of: m, mm, cm, in, ft (or set MESH_SCALE explicitly)."
    )
_scale_override = os.getenv("MESH_SCALE", "").strip()
MESH_SCALE = (float(_scale_override) if _scale_override
              else UNIT_TO_METRES[MODEL_UNITS])

# Mesh quality presets. Individual variables below override any preset value.
#   coarse: quick sanity check (~tens of thousands of cells, no boundary layer)
#   medium: first usable results (~0.3-1 million cells, 3 prism layers)
#   fine:   better accuracy (several million cells, 5 prism layers; needs RAM/time)
MESH_PRESETS = {
    "coarse": dict(min=1, max=2, layers=0, glob=2_000_000, loc=1_000_000),
    "medium": dict(min=3, max=4, layers=3, glob=5_000_000, loc=3_000_000),
    "fine":   dict(min=4, max=5, layers=5, glob=12_000_000, loc=6_000_000),
}
MESH_QUALITY = env("MESH_QUALITY", "medium").lower()
if MESH_QUALITY not in MESH_PRESETS:
    raise SystemExit(
        f"ERROR: unknown MESH_QUALITY '{MESH_QUALITY}'. Use coarse, medium or fine.")
_preset = MESH_PRESETS[MESH_QUALITY]

BACKGROUND_CELLS_PER_LENGTH = float(env("BACKGROUND_CELLS_PER_LENGTH", "16"))
MAX_BACKGROUND_NX = int(env("MAX_BACKGROUND_NX", "100"))
MAX_BACKGROUND_NY = int(env("MAX_BACKGROUND_NY", "70"))
MAX_BACKGROUND_NZ = int(env("MAX_BACKGROUND_NZ", "60"))
MAX_GLOBAL_CELLS = int(env("MAX_GLOBAL_CELLS", str(_preset["glob"])))
MAX_LOCAL_CELLS = int(env("MAX_LOCAL_CELLS", str(_preset["loc"])))
SURFACE_REFINEMENT_MIN = int(env("SURFACE_REFINEMENT_MIN", str(_preset["min"])))
SURFACE_REFINEMENT_MAX = int(env("SURFACE_REFINEMENT_MAX", str(_preset["max"])))
# Prism (boundary-layer) cells on the aircraft surface; 0 disables.
LAYERS = int(env("LAYERS", str(_preset["layers"])))
# Refinement level of the box around the body and wake; 0 disables.
WAKE_LEVEL = int(env("WAKE_LEVEL", str(max(SURFACE_REFINEMENT_MAX - 2, 1)
                                        if SURFACE_REFINEMENT_MAX >= 2 else 0)))

# Keep only the last N written time directories (0 = keep all).
PURGE_WRITE = int(env("PURGE_WRITE", "0"))
# RESTART=1 continues the existing case from its latest saved time instead of
# rebuilding it: the mesh and settings are reused and it runs on until iteration
# MAX_ITER (a total, not extra iterations).
RESTART = env("RESTART", "0").lower() in ("1", "true", "yes", "on")

# Parallel solve (decomposePar + mpirun). 1 = serial.
NPROCS = int(env("NPROCS", "1"))
MPIRUN_ARGS = env("MPIRUN_ARGS", "--allow-run-as-root --oversubscribe")



def find_openfoam_bashrc() -> str:
    """Locate OpenFOAM's etc/bashrc. Override with OPENFOAM_BASHRC if needed."""
    explicit = os.getenv("OPENFOAM_BASHRC")
    if explicit:
        if not Path(explicit).is_file():
            raise FileNotFoundError(f"OPENFOAM_BASHRC does not exist: {explicit}")
        return explicit

    candidates: list[Path] = []
    project_dir = os.getenv("WM_PROJECT_DIR")
    if project_dir:
        candidates.append(Path(project_dir) / "etc" / "bashrc")
    candidates += [
        Path("/opt/OpenFOAM-v2506/etc/bashrc"),
        Path("/usr/lib/openfoam/openfoam2506/etc/bashrc"),
    ]
    for pattern in ("/opt/OpenFOAM-v*/etc/bashrc",
                    "/opt/openfoam*/etc/bashrc",
                    "/usr/lib/openfoam/openfoam*/etc/bashrc"):
        candidates += sorted(Path("/").glob(pattern.lstrip("/")))

    for path in candidates:
        if path.is_file():
            return str(path)
    raise FileNotFoundError(
        "Could not find OpenFOAM's etc/bashrc. Set OPENFOAM_BASHRC to its path "
        "(inside the container: find / -name bashrc -path '*openfoam*')."
    )



def run(command: str, log_name: str | None = None) -> None:
    """Run an OpenFOAM command and stream its output to Docker logs."""
    print(f"\n>>> {command}", flush=True)

    # Fail if OpenFOAM's environment cannot be loaded. Silently ignoring a
    # failed bashrc can lead to confusing 'command not found' errors later.
    full_cmd = (
        f"source '{find_openfoam_bashrc()}' && "
        f"cd '{CASE}' && "
        f"{command}"
    )

    if log_name:
        log_path = CASE / log_name
        with log_path.open("w", buffering=1) as log:
            process = subprocess.Popen(
                ["bash", "-lc", full_cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )

            assert process.stdout is not None
            for line in process.stdout:
                print(line, end="", flush=True)
                log.write(line)

            returncode = process.wait()
            if returncode != 0:
                raise subprocess.CalledProcessError(returncode, command)
    else:
        subprocess.run(
            ["bash", "-lc", full_cmd],
            check=True,
        )


def write(path: str, content: str) -> None:
    target = CASE / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content.strip() + "\n")


def foam_header(class_name: str, object_name: str) -> str:
    return f"""FoamFile
{{
    version     2.0;
    format      ascii;
    class       {class_name};
    object      {object_name};
}}"""


def prepare_geometry():
    global CHORD, AREA
    GEOMETRY.parent.mkdir(parents=True, exist_ok=True)
    if GEOMETRY.exists():
        mesh = trimesh.load(GEOMETRY, force="mesh")
        if not isinstance(mesh, trimesh.Trimesh) or len(mesh.faces) == 0:
            raise RuntimeError(
                f"Could not read a triangle mesh from {GEOMETRY}")
        print(f"Loaded geometry: {GEOMETRY} ({len(mesh.faces)} triangles)")
        mesh.apply_scale(MESH_SCALE)
        print(f"Model units: {MODEL_UNITS} (scale to metres: {MESH_SCALE:g})")
        if not mesh.is_watertight:
            print("WARNING: STL is not watertight; snappyHexMesh may leak or "
                  "produce a poor mesh. Repair the surface if meshing fails.",
                  flush=True)
        try:
            # Needs scipy or networkx; skip this advisory check if missing.
            n_bodies = len(mesh.split(only_watertight=False))
            if n_bodies > 1:
                print(f"WARNING: STL contains {n_bodies} disconnected bodies.",
                      flush=True)
        except Exception as exc:  # noqa: BLE001 - purely informational
            print(f"Note: skipped disconnected-body check ({exc}).", flush=True)
        lo, hi = mesh.bounds
        if abs(hi[1]) < 1e-6 * max(mesh.extents) or abs(lo[1]) < 1e-6 * max(mesh.extents):
            print("WARNING: geometry ends on the y=0 plane (looks like a half "
                  "model). It is recentred and simulated as a full body in a "
                  "box; it is NOT treated as a symmetry-plane half model.",
                  flush=True)
    else:
        print(
            f"No STL found at {GEOMETRY}; creating a simple rectangular-wing test geometry.")
        # A basic finite-thickness wing-like box. Replace with your own STL for real work.
        mesh = trimesh.creation.box(
            extents=[CHORD or 1.0, max(3.0 * (CHORD or 1.0), 1.0),
                     0.06 * (CHORD or 1.0)])

    # Planform (top-view) area and mean chord of the un-pitched geometry.
    planform = 0.5 * float(
        (np.abs(mesh.face_normals[:, 2]) * mesh.area_faces).sum())
    span = float(mesh.extents[1])
    if AREA_RAW == "auto":
        AREA = planform
    if CHORD_RAW == "auto":
        CHORD = planform / span if span > 0 else float(mesh.extents[0])
    print(f"Reference area: {AREA:.6g} m^2"
          f"{' (auto, planform)' if AREA_RAW == 'auto' else ''}; "
          f"reference chord: {CHORD:.6g} m"
          f"{' (auto, area/span)' if CHORD_RAW == 'auto' else ''}", flush=True)

    if ANGLE_OF_ATTACK != 0.0:
        pivot = mesh.bounds.mean(axis=0)
        mesh.apply_transform(trimesh.transformations.rotation_matrix(
            math.radians(ANGLE_OF_ATTACK), [0, 1, 0], point=pivot))
        print(f"Pitched geometry by {ANGLE_OF_ATTACK:g} deg (positive = nose up); "
              "flow stays along +X.", flush=True)

    bounds = mesh.bounds.copy()
    centre = bounds.mean(axis=0)
    mesh.apply_translation(-centre)
    bounds = mesh.bounds.copy()

    # Use a stable name for snappyHexMesh's surface patch.
    tri_dir = CASE / "constant" / "triSurface"
    tri_dir.mkdir(parents=True, exist_ok=True)
    mesh.export(tri_dir / "aircraft.stl")

    ext = bounds[1] - bounds[0]
    if min(ext) <= 0:
        raise RuntimeError(
            "Geometry has zero extent in at least one direction.")
    characteristic = max(float(ext[0]), float(ext[1]), float(ext[2]))
    return bounds, ext, characteristic


def write_case(bounds, ext, length):
    xmin, ymin, zmin = bounds[0]
    xmax, ymax, zmax = bounds[1]

    # A generous far-field box: 5 characteristic lengths upstream and
    # 15 downstream. Side/top/bottom boundaries are symmetry planes.
    x0, x1 = xmin - 5.0 * length, xmax + 15.0 * length
    yhalf = max(5.0 * length, 2.5 * float(ext[1]))
    zhalf = max(5.0 * length, 2.5 * float(ext[2]))
    y0, y1 = -yhalf, yhalf
    z0, z1 = -zhalf, zhalf

    # Coarse background grid; snappyHexMesh refines around the STL.
    # A target spacing of characteristic_length / 16 and conservative caps
    # keep the initial mesh around a few hundred thousand cells for a typical
    # aircraft case, rather than starting with millions of cells.
    if BACKGROUND_CELLS_PER_LENGTH <= 0:
        raise ValueError("BACKGROUND_CELLS_PER_LENGTH must be positive.")

    target = length / BACKGROUND_CELLS_PER_LENGTH
    nx = max(24, min(MAX_BACKGROUND_NX, math.ceil((x1 - x0) / target)))
    ny = max(20, min(MAX_BACKGROUND_NY, math.ceil((y1 - y0) / target)))
    nz = max(20, min(MAX_BACKGROUND_NZ, math.ceil((z1 - z0) / target)))

    print(
        "Background mesh dimensions: "
        f"{nx} x {ny} x {nz} = {nx * ny * nz:,} cells",
        flush=True,
    )

    write("system/blockMeshDict", f"""
{foam_header("dictionary", "blockMeshDict")}
convertToMeters 1;
vertices
(
    ({x0} {y0} {z0})
    ({x1} {y0} {z0})
    ({x1} {y1} {z0})
    ({x0} {y1} {z0})
    ({x0} {y0} {z1})
    ({x1} {y0} {z1})
    ({x1} {y1} {z1})
    ({x0} {y1} {z1})
);
blocks
(
    hex (0 1 2 3 4 5 6 7) ({nx} {ny} {nz}) simpleGrading (1 1 1)
);
edges ();
boundary
(
    inlet
    {{
        type patch;
        faces ((0 4 7 3));
    }}
    outlet
    {{
        type patch;
        faces ((1 2 6 5));
    }}
    farfield
    {{
        type symmetry;
        faces
        (
            (0 1 5 4)
            (3 7 6 2)
            (0 3 2 1)
            (4 5 6 7)
        );
    }}
);
mergePatchPairs ();
""")

    write("system/surfaceFeatureExtractDict", f"""
{foam_header("dictionary", "surfaceFeatureExtractDict")}
aircraft.stl
{{
    extractionMethod    extractFromSurface;
    extractFromSurfaceCoeffs
    {{
        includedAngle   150;
    }}
    writeObj            no;
}}
""")

    # Box around the body and wake that is refined in the volume.
    if WAKE_LEVEL > 0:
        pad = 0.3 * length
        wx0, wx1 = xmin - pad, xmax + 2.0 * length
        wy0, wy1 = ymin - pad, ymax + pad
        wz0, wz1 = zmin - pad, zmax + pad
        wake_geometry = f"""    wakeBox
    {{
        type searchableBox;
        min ({wx0} {wy0} {wz0});
        max ({wx1} {wy1} {wz1});
    }}"""
        wake_region = f"""        wakeBox
        {{
            mode inside;
            levels ((1e15 {WAKE_LEVEL}));
        }}"""
    else:
        wake_geometry = ""
        wake_region = ""

    if LAYERS > 0:
        layers_block = f"""layers
    {{
        aircraft
        {{
            nSurfaceLayers {LAYERS};
        }}
    }}"""
    else:
        layers_block = "layers {}"

    write("system/snappyHexMeshDict", f"""
{foam_header("dictionary", "snappyHexMeshDict")}
castellatedMesh true;
snap            true;
addLayers       {str(LAYERS > 0).lower()};

geometry
{{
    aircraft.stl
    {{
        type triSurfaceMesh;
        name aircraft;
    }}
{wake_geometry}
}};

castellatedMeshControls
{{
    maxLocalCells {MAX_LOCAL_CELLS};
    maxGlobalCells {MAX_GLOBAL_CELLS};
    minRefinementCells 10;
    maxLoadUnbalance 0.10;
    nCellsBetweenLevels 3;

    features ();

    refinementSurfaces
    {{
        aircraft
        {{
            level ({SURFACE_REFINEMENT_MIN} {SURFACE_REFINEMENT_MAX});
            patchInfo
            {{
                type wall;
            }}
        }}
    }}

    resolveFeatureAngle 30;
    refinementRegions
    {{
{wake_region}
    }}

    // Guaranteed outside the body and inside the upstream part of the domain.
    locationInMesh ({xmin - 2.0 * length} 0 0);
    allowFreeStandingZoneFaces true;
}}

snapControls
{{
    nSmoothPatch 3;
    tolerance 2.0;
    nSolveIter 100;
    nRelaxIter 5;
    nFeatureSnapIter 10;
    implicitFeatureSnap false;
    explicitFeatureSnap false;
    multiRegionFeatureSnap false;
}}

addLayersControls
{{
    relativeSizes true;
    {layers_block}
    expansionRatio 1.2;
    finalLayerThickness 0.4;
    minThickness 0.1;
    nGrow 0;
    featureAngle 60;
    slipFeatureAngle 30;
    nRelaxIter 3;
    nSmoothSurfaceNormals 1;
    nSmoothNormals 3;
    nSmoothThickness 10;
    maxFaceThicknessRatio 0.5;
    maxThicknessToMedialRatio 0.3;
    minMedialAxisAngle 90;
    nBufferCellsNoExtrude 0;
    nLayerIter 50;
}}

meshQualityControls
{{
    #include "meshQualityDict"
}}
mergeTolerance 1e-6;
""")

    write("system/meshQualityDict", f"""
{foam_header("dictionary", "meshQualityDict")}
maxNonOrtho 65;
maxBoundarySkewness 20;
maxInternalSkewness 4;
maxConcave 80;
minVol 1e-13;
minTetQuality 1e-15;
minArea -1;
minTwist 0.02;
minDeterminant 0.001;
minFaceWeight 0.02;
minVolRatio 0.01;
minTriangleTwist -1;
nSmoothScale 4;
errorReduction 0.75;
""")

    write("system/controlDict", f"""
{foam_header("dictionary", "controlDict")}
application simpleFoam;
startFrom startTime;
startTime 0;
stopAt endTime;
endTime {MAX_ITER};
deltaT 1;
writeControl timeStep;
writeInterval {max(100, MAX_ITER // 5)};
purgeWrite {PURGE_WRITE};
writeFormat ascii;
writePrecision 8;
writeCompression off;
timeFormat general;
timePrecision 6;
runTimeModifiable true;

functions
{{
    forceCoeffs
    {{
        type            forceCoeffs;
        libs            ("libforces.so");
        patches         (aircraft);
        rho             rhoInf;
        rhoInf          {RHO};
        liftDir         (0 0 1);
        dragDir         (1 0 0);
        pitchAxis       (0 1 0);
        CofR            (0 0 0);
        magUInf          {U_INF};
        lRef             {CHORD};
        Aref             {AREA};
        writeControl     timeStep;
        writeInterval    10;
    }}
}}
""")

    write("system/fvSchemes", f"""
{foam_header("dictionary", "fvSchemes")}
ddtSchemes {{ default steadyState; }}
gradSchemes {{ default cellLimited Gauss linear 1; }}
divSchemes
{{
    default none;
    div(phi,U) bounded Gauss linearUpwind grad(U);
    div(phi,k) bounded Gauss upwind;
    div(phi,omega) bounded Gauss upwind;
    div((nuEff*dev2(T(grad(U))))) Gauss linear;
}}
laplacianSchemes {{ default Gauss linear corrected; }}
interpolationSchemes {{ default linear; }}
snGradSchemes {{ default corrected; }}
wallDist {{ method meshWave; }}
""")

    write("system/fvSolution", f"""
{foam_header("dictionary", "fvSolution")}

solvers
{{
    p
    {{
        solver PCG;
        preconditioner DIC;
        tolerance 1e-7;
        relTol 0.01;
    }}

    "(U|k|omega)"
    {{
        solver smoothSolver;
        smoother symGaussSeidel;
        tolerance 1e-7;
        relTol 0.05;
    }}
}}

SIMPLE
{{
    nNonOrthogonalCorrectors 1;
    consistent yes;

    residualControl
    {{
        p 1e-4;
        U 1e-5;
        "(k|omega)" 1e-5;
    }}
}}

relaxationFactors
{{
    fields
    {{
        p 0.2;
    }}

    equations
    {{
        U 0.5;
        k 0.5;
        omega 0.5;
    }}
}}
""")

    k = 1.5 * (U_INF * TI) ** 2
    omega = math.sqrt(k) / (0.09 ** 0.25 * max(0.07 * CHORD, 1e-4))

    write("constant/turbulenceProperties", f"""
{foam_header("dictionary", "turbulenceProperties")}
simulationType RAS;
RAS
{{
    RASModel kOmegaSST;
    turbulence on;
    printCoeffs on;
}}
""")
    
    write("constant/transportProperties", f"""
{foam_header("dictionary", "transportProperties")}
transportModel  Newtonian;
nu              [0 2 -1 0 0 0 0] {NU};
""")

    write("0/U", f"""
{foam_header("volVectorField", "U")}
dimensions [0 1 -1 0 0 0 0];
internalField uniform ({U_INF} 0 0);
boundaryField
{{
    inlet {{ type fixedValue; value uniform ({U_INF} 0 0); }}
    outlet {{ type zeroGradient; }}
    farfield {{ type symmetry; }}
    aircraft {{ type noSlip; }}
}}
""")

    write("0/p", f"""
{foam_header("volScalarField", "p")}
dimensions [0 2 -2 0 0 0 0];
internalField uniform 0;
boundaryField
{{
    inlet {{ type zeroGradient; }}
    outlet {{ type fixedValue; value uniform 0; }}
    farfield {{ type symmetry; }}
    aircraft {{ type zeroGradient; }}
}}
""")

    write("0/k", f"""
{foam_header("volScalarField", "k")}
dimensions [0 2 -2 0 0 0 0];
internalField uniform {k};
boundaryField
{{
    inlet {{ type fixedValue; value uniform {k}; }}
    outlet {{ type zeroGradient; }}
    farfield {{ type symmetry; }}
    aircraft {{ type kqRWallFunction; value uniform {k}; }}
}}
""")

    write("0/omega", f"""
{foam_header("volScalarField", "omega")}
dimensions [0 0 -1 0 0 0 0];
internalField uniform {omega};
boundaryField
{{
    inlet {{ type fixedValue; value uniform {omega}; }}
    outlet {{ type zeroGradient; }}
    farfield {{ type symmetry; }}
    aircraft {{ type omegaWallFunction; value uniform {omega}; }}
}}
""")

    write("0/nut", f"""
{foam_header("volScalarField", "nut")}
dimensions [0 2 -1 0 0 0 0];
internalField uniform 0;
boundaryField
{{
    inlet {{ type calculated; value uniform 0; }}
    outlet {{ type calculated; value uniform 0; }}
    farfield {{ type symmetry; }}
    aircraft {{ type nutkWallFunction; value uniform 0; }}
}}
""")


def latest_time_dir() -> tuple[float, str]:
    """Latest numeric time directory in the case, as (value, directory name)."""
    best = (-1.0, "")
    for d in CASE.iterdir():
        if d.is_dir():
            try:
                value = float(d.name)
            except ValueError:
                continue
            if value > best[0]:
                best = (value, d.name)
    return best


def prepare_restart() -> str | None:
    """Point the existing case's controlDict at its latest time. Returns the log suffix."""
    global CHORD, AREA, U_INF
    if not (CASE / "constant" / "polyMesh" / "faces").is_file():
        raise RuntimeError(
            f"RESTART=1 needs an existing case with a mesh in {CASE}. "
            "Run once without RESTART first.")
    value, name = latest_time_dir()
    if value <= 0:
        raise RuntimeError(
            f"RESTART=1 found no saved time after 0 in {CASE}; nothing to continue from.")

    control = CASE / "system" / "controlDict"
    text = control.read_text()
    # MAX_ITER is the total target, so only the remaining iterations are run.
    if value >= MAX_ITER:
        print(f"The case is already at iteration {name}, which is not below MAX_ITER "
              f"= {MAX_ITER}, so there is nothing to solve. Raise MAX_ITER to continue, "
              f"e.g. MAX_ITER={int(value) + 1000}. Only the wallShearStress field is "
              "refreshed.", flush=True)
        return None
    remaining = MAX_ITER - value
    end_text = f"{int(MAX_ITER)}"
    for pattern, replacement in (
        (r"^startFrom\s+\w+;", "startFrom latestTime;"),
        (r"^endTime\s+[^;]+;", f"endTime {end_text};"),
        (r"^purgeWrite\s+\d+;", f"purgeWrite {PURGE_WRITE};"),
    ):
        text, count = re.subn(pattern, replacement, text, count=1, flags=re.M)
        if count != 1:
            raise RuntimeError(f"Could not update '{pattern}' in {control}")
    control.write_text(text)

    # Reference values for the summary come from the existing case.
    for key in ("lRef", "Aref", "magUInf"):
        match = re.search(rf"^\s*{key}\s+([^;\s]+);", text, flags=re.M)
        if match:
            value_f = float(match.group(1))
            if key == "lRef":
                CHORD = value_f
            elif key == "Aref":
                AREA = value_f
            else:
                U_INF = value_f
    print(f"Restarting from iteration {name}; running up to iteration {end_text} "
          f"({remaining:g} remaining of MAX_ITER = {MAX_ITER}). Mesh and settings "
          "are reused; only MAX_ITER, NPROCS and PURGE_WRITE take effect.", flush=True)
    return name


def require_mesh(after: str) -> None:
    """Stop with a clear message if a step did not leave a mesh behind."""
    poly = CASE / "constant" / "polyMesh"
    missing = [f for f in ("points", "faces", "owner", "neighbour", "boundary")
               if not (poly / f).is_file()]
    if missing:
        listing = sorted(x.name for x in poly.iterdir()) if poly.is_dir() else "no polyMesh directory"
        raise RuntimeError(
            f"No valid mesh in constant/polyMesh after {after} (missing: "
            f"{', '.join(missing)}; found: {listing}). See results/{CASE_NAME}/log.{after.split()[0]}.")


def compute_wall_shear() -> None:
    """Write the wallShearStress field into every saved time (used for surface
    streamlines in ParaView). Best effort: a failure does not stop the run."""
    try:
        run("simpleFoam -postProcess -func wallShearStress -noZero",
            "log.wallShearStress")
    except subprocess.CalledProcessError:
        print("WARNING: could not compute wallShearStress; surface streamlines "
              "will be skipped in ParaView (see log.wallShearStress).", flush=True)


def print_summary(log_name: str = "log.simpleFoam") -> None:
    """Print convergence status and the final force coefficients."""
    try:
        log_text = (CASE / log_name).read_text(errors="replace")
        converged = [l.strip() for l in log_text.splitlines()
                     if "solution converged" in l.lower()]
        print("\n=== Result summary ===")
        print(converged[0] if converged else
              f"Residual targets not met within {MAX_ITER} iterations "
              "(check log.simpleFoam; the force coefficients may still be "
              "usable if they have flattened out).")

        def _start_time(path):
            try:
                return float(path.parent.name)
            except ValueError:
                return -1.0

        files = sorted((CASE / "postProcessing" / "forceCoeffs").glob("*/*.dat"),
                       key=_start_time)
        files = [f for f in files if "coefficient" in f.name.lower()] or files
        if not files:
            print("No forceCoeffs output found.")
            return
        header, rows = None, []
        for line in files[-1].read_text().splitlines():
            if line.startswith("#"):
                if "Time" in line:
                    header = line.lstrip("# ").split()
            elif line.strip():
                rows.append([float(x) for x in line.split()])
        if header is None or not rows:
            print("forceCoeffs file has no data yet.")
            return
        data = np.array([r for r in rows if len(r) == len(header)])
        tail = data[-max(1, len(data) // 10):]
        print(f"Reference: area {AREA:.4g} m^2, chord {CHORD:.4g} m, "
              f"U {U_INF:g} m/s, alpha {ANGLE_OF_ATTACK:g} deg")
        print(f"{'coefficient':<10} {'final':>12} {'mean(last 10%)':>16}")
        for name in ("Cd", "Cl", "CmPitch", "Cm"):
            if name in header:
                i = header.index(name)
                print(f"{name:<10} {data[-1, i]:>12.5f} {tail[:, i].mean():>16.5f}")
        print(f"(from {files[-1].relative_to(CASE)})")
    except Exception as exc:  # noqa: BLE001 - summary is best effort
        print(f"Could not summarise results: {exc}")


def main():
    if U_INF <= 0 or RHO <= 0 or NU <= 0 or CHORD < 0 or AREA < 0:
        raise ValueError(
            "SPEED, AIR_DENSITY, KINEMATIC_VISCOSITY, CHORD and WING_AREA must be positive.")
    if NPROCS < 1 or LAYERS < 0 or WAKE_LEVEL < 0:
        raise ValueError("NPROCS must be >= 1; LAYERS and WAKE_LEVEL must be >= 0.")
    if not 0 < TI < 1:
        raise ValueError(
            "TURBULENCE_INTENSITY must be a fraction between 0 and 1.")
    if MAX_ITER <= 0:
        raise ValueError("MAX_ITER must be positive.")
    if MESH_SCALE <= 0:
        raise ValueError("MESH_SCALE must be positive.")
    if U_INF > 100:
        print("WARNING: SPEED > 100 m/s is outside the incompressible "
              "(Mach < ~0.3) assumption of simpleFoam.", flush=True)
    if MAX_GLOBAL_CELLS <= 0 or MAX_LOCAL_CELLS <= 0:
        raise ValueError("Mesh cell limits must be positive.")
    if SURFACE_REFINEMENT_MIN < 0 or SURFACE_REFINEMENT_MAX < SURFACE_REFINEMENT_MIN:
        raise ValueError("Invalid surface refinement levels.")

    if RESTART:
        if not CASE.exists():
            raise RuntimeError(
                f"RESTART=1 but there is no case at {CASE}. Run once without RESTART first.")
        restart_name = prepare_restart()
        if restart_name is None:
            compute_wall_shear()
            return
        log_name = f"log.simpleFoam.restart-{restart_name}"
        print("\n=== OpenFOAM pipeline (restart) ===", flush=True)
        if NPROCS > 1:
            run("decomposePar -force -latestTime", "log.decomposePar")
            run(f"mpirun {MPIRUN_ARGS} -np {NPROCS} simpleFoam -parallel", log_name)
            run("reconstructPar -latestTime", "log.reconstructPar")
        else:
            run("simpleFoam", log_name)
        compute_wall_shear()
        print_summary(log_name)
        print("\nRestart finished.")
        print(f"Open results/{CASE_NAME}/case.foam in ParaView to inspect the fields.")
        return

    if CASE.exists():
        print(f"Removing previous case directory: {CASE}", flush=True)
        shutil.rmtree(CASE)
    CASE.mkdir(parents=True)

    bounds, ext, length = prepare_geometry()
    if CHORD <= 0 or AREA <= 0:
        raise ValueError("CHORD and WING_AREA must be positive (or 'auto').")
    write_case(bounds, ext, length)

    print("\n=== Configuration ===", flush=True)
    print(f"Characteristic length: {length:.6g} m", flush=True)
    print(f"Background cells per length: {BACKGROUND_CELLS_PER_LENGTH}", flush=True)
    print(
        f"Surface refinement: {SURFACE_REFINEMENT_MIN} "
        f"to {SURFACE_REFINEMENT_MAX}",
        flush=True,
    )
    print(f"Maximum global cells: {MAX_GLOBAL_CELLS:,}", flush=True)
    print(f"Maximum simpleFoam iterations: {MAX_ITER:,}", flush=True)
    print(f"Mesh quality: {MESH_QUALITY}; prism layers: {LAYERS}; "
          f"wake box level: {WAKE_LEVEL}; angle of attack: {ANGLE_OF_ATTACK:g} deg; "
          f"processes: {NPROCS}", flush=True)

    print("\n=== OpenFOAM pipeline ===", flush=True)
    (CASE / "case.foam").touch()
    run("blockMesh", "log.blockMesh")
    require_mesh("blockMesh")
    run("surfaceFeatureExtract", "log.surfaceFeatureExtract")
    run("snappyHexMesh -overwrite", "log.snappyHexMesh")
    require_mesh("snappyHexMesh")
    run("checkMesh", "log.checkMesh")
    if NPROCS > 1:
        write("system/decomposeParDict", f"""
{foam_header("dictionary", "decomposeParDict")}
numberOfSubdomains {NPROCS};
method scotch;
""")
        run("decomposePar -force", "log.decomposePar")
        run(f"mpirun {MPIRUN_ARGS} -np {NPROCS} simpleFoam -parallel",
            "log.simpleFoam")
        run("reconstructPar -latestTime", "log.reconstructPar")
    else:
        run("simpleFoam", "log.simpleFoam")

    compute_wall_shear()
    print_summary()

    print("\nSimulation finished.")
    print(f"Case and fields: {CASE}")
    print(f"Force coefficients: {CASE / 'postProcessing' / 'forceCoeffs'}")
    print(f"Open results/{CASE_NAME}/case.foam in ParaView to inspect pressure and velocity fields.")


if __name__ == "__main__":
    try:
        main()
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        sys.exit(1)
    except subprocess.CalledProcessError as exc:
        print(
            f"\nERROR: command failed with exit code {exc.returncode}", file=sys.stderr)
        print("Inspect the corresponding log.* file under results/<case-name>/", file=sys.stderr)
        sys.exit(exc.returncode)
