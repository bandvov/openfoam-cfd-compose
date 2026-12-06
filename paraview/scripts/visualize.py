#!/usr/bin/env pvpython
"""Render one CFD image from an OpenFOAM case.

FIELD       U      velocity magnitude on a slice
            p      pressure coefficient Cp on a slice (kinematic p/rho if the free-stream
                   speed cannot be read from the case)
            psurf  kinematic pressure on the aircraft surface (3D view)
            cp_top / cp_bottom  surface pressure coefficient Cp seen from above / below
            cpplot -Cp along the aircraft at spanwise stations (CSV + chart, see CP_STATIONS)
            streamlines  3D streamlines coloured by speed, plus streamlines drawn on
                         the aircraft surface from the wall shear stress (3D view)
SLICE_AXIS  x | y | z   slice plane normal (ignored for psurf)
              z = top view of the mid-height plane, y = side view of the mid-span plane
SLICE_POS   slice position as a fraction of the body's half-extent along the slice axis,
            measured from the body centre (0 = centre, 0.5 = halfway to the edge)
CP_STATIONS comma-separated spanwise stations for cpplot, as fractions of the half-span
            (default 0,0.5)
ZOOM        body (default) frames the aircraft and its wake; full shows the whole domain
"""

from paraview.simple import *
import os
import re

CASE_FILE = os.getenv("CASE_FILE", "/workspace/results/aircraft/case.foam")
OUTPUT_DIR = os.getenv("OUTPUT_DIR", "/data")
FIELD = os.getenv("FIELD", "U")
SLICE_AXIS = os.getenv("SLICE_AXIS", "z").lower()
ZOOM = os.getenv("ZOOM", "body").lower()
SLICE_POS = float(os.getenv("SLICE_POS", "0") or 0)
CP_STATIONS = os.getenv("CP_STATIONS", "0,0.5")

IMAGE_WIDTH = int(os.getenv("IMAGE_WIDTH", "1920"))
IMAGE_HEIGHT = int(os.getenv("IMAGE_HEIGHT", "1080"))
STREAM_STYLE = os.getenv("STREAM_STYLE", "showcase").lower()   # showcase | classic
# Streamline density multiplier: 1.0 = default, 0.5 = half as many lines, 2 = twice.
STREAM_DENSITY = max(0.1, float(os.getenv("STREAM_DENSITY", "1.0")))
# Streamline thickness multiplier: 1.0 = previous thickness, 0.5 = half (default).
STREAM_THICKNESS = max(0.05, float(os.getenv("STREAM_THICKNESS", "0.5")))
ASPECT = IMAGE_WIDTH / IMAGE_HEIGHT


def log(message):
    print(message, flush=True)


def latest_time_of(reader):
    times = reader.TimestepValues
    # pvpython returns a bare float when there is only one timestep
    if isinstance(times, (int, float)):
        times = [times]
    times = list(times)
    return max(times) if times else 0


def find_body_region(reader):
    """Name of the aircraft patch in the reader's mesh regions, or None."""
    try:
        names = list(reader.MeshRegions.Available)
    except Exception:
        return None
    for name in names:
        if name.lower().endswith("aircraft"):
            return name
    return None


def pick_preset(lut, names=("Turbo", "Jet", "Cool to Warm")):
    for name in names:
        try:
            if lut.ApplyPreset(name, True):
                return name
        except Exception:
            continue
    return None


def free_stream_speed(default=None):
    """Free-stream speed from the case's controlDict (magUInf), if readable."""
    try:
        path = os.path.join(os.path.dirname(CASE_FILE), "system", "controlDict")
        with open(path) as handle:
            match = re.search(r"magUInf\s+([0-9.eE+-]+);", handle.read())
        return float(match.group(1)) if match else default
    except OSError:
        return default


def try_set(obj, name, value):
    try:
        setattr(obj, name, value)
        return True
    except Exception:
        return False


def place_bar(bar, location):
    for candidate in (location, location.replace(" ", "")):
        if try_set(bar, "WindowLocation", candidate):
            return


def make_cp(source, u_inf, association):
    """Calculator that adds Cp = p / (0.5 U_inf^2). p is kinematic (p/rho)."""
    calc = Calculator(registrationName="Cp_" + association.split()[0], Input=source)
    calc.AttributeType = association
    calc.ResultArrayName = "Cp"
    calc.Function = f"p/{0.5 * u_inf * u_inf}"
    return calc


def style_cp_lut(lut):
    pick_preset(lut)
    lut.RescaleTransferFunction(-1.2, 1.0)
    lut.AutomaticRescaleRangeMode = "Never"


def render_cp_surface(view, body, latest, bb, u_inf, side):
    """Surface pressure coefficient seen from above (top) or below (bottom)."""
    cx, cy, cz = (bb[0] + bb[1]) / 2, (bb[2] + bb[3]) / 2, (bb[4] + bb[5]) / 2
    bx, by, bz = bb[1] - bb[0], bb[3] - bb[2], bb[5] - bb[4]
    size = max(bx, by, bz)

    cp = make_cp(body, u_inf, "Point Data")
    cp.UpdatePipeline(time=latest)
    display = Show(cp, view)
    display.Representation = "Surface"
    ColorBy(display, ("POINTS", "Cp"))
    lut = GetColorTransferFunction("Cp")
    style_cp_lut(lut)
    display.SetScalarBarVisibility(view, True)
    bar = GetScalarBar(lut, view)
    bar.Title = f"Pressure coefficient Cp ({side} view)"
    bar.ComponentTitle = ""

    Render(view)
    view.CameraParallelProjection = 1
    view.CameraFocalPoint = [cx, cy, cz]
    if side == "top":       # X right, Y up
        view.CameraPosition = [cx, cy, cz + 100 * size]
        view.CameraViewUp = [0, 1, 0]
    else:                   # seen from below, X still to the right
        view.CameraPosition = [cx, cy, cz - 100 * size]
        view.CameraViewUp = [0, -1, 0]
    view.CameraParallelScale = max(0.62 * by, 0.60 * bx / ASPECT, 0.1 * size)
    Render(view)
    out = os.path.join(OUTPUT_DIR, f"{CASE_NAME()}_cp_{side}.png")
    SaveScreenshot(out, view, ImageResolution=[IMAGE_WIDTH, IMAGE_HEIGHT])
    log(f"Screenshot saved: {out}")
    log("=== SUCCESS ===")


def export_cp_sections(body, latest, bb, u_inf):
    """-Cp along the aircraft at spanwise stations: CSV files plus a chart each."""
    cy = (bb[2] + bb[3]) / 2
    by = bb[3] - bb[2]
    stations = []
    for token in CP_STATIONS.split(","):
        token = token.strip()
        if token:
            stations.append(float(token))
    if not stations:
        stations = [0.0]

    cp = make_cp(body, u_inf, "Point Data")
    cp.UpdatePipeline(time=latest)
    wrote = 0
    for frac in stations:
        tag = f"y{frac:g}"
        y0 = cy + frac * by / 2.0
        section = Slice(registrationName=f"Section_{tag}", Input=cp)
        section.SliceType = "Plane"
        section.SliceType.Origin = [0, y0, 0]
        section.SliceType.Normal = [0, 1, 0]
        section.UpdatePipeline(time=latest)
        info = section.GetDataInformation()
        if info.GetNumberOfPoints() == 0:
            log(f"Station {tag}: the plane y={y0:.4g} does not cut the aircraft; skipped")
            continue

        csv_path = os.path.join(OUTPUT_DIR, f"{CASE_NAME()}_cp_{tag}.csv")
        try:
            SaveData(csv_path, proxy=section, PointDataArrays=["Cp"],
                     Precision=6, FieldAssociation="Point Data")
        except Exception:
            SaveData(csv_path, proxy=section)
        log(f"CSV saved: {csv_path} (columns include Points:0 = x, Points:2 = z, Cp)")
        wrote += 1

        # Chart: upper and lower surface of the section, -Cp so suction plots upward.
        try:
            sb = section.GetDataInformation().GetBounds()
            zmid = (sb[4] + sb[5]) / 2.0
            chart = CreateView("XYChartView")
            chart.ViewSize = [1400, 900]
            chart.ChartTitle = f"Pressure distribution at y = {y0:.3g} m"
            chart.LeftAxisTitle = "-Cp  (suction up)"
            chart.BottomAxisTitle = "x [m]"
            try_set(chart, "ShowLegend", 1)
            for name, invert, colour in (("upper surface", 0, [0.1, 0.35, 0.95]),
                                         ("lower surface", 1, [0.9, 0.2, 0.1])):
                half = Clip(registrationName=f"Clip_{tag}_{name[:5]}", Input=section)
                half.ClipType = "Plane"
                half.ClipType.Origin = [0, 0, zmid]
                half.ClipType.Normal = [0, 0, 1]
                half.Invert = invert
                neg = Calculator(registrationName=f"NegCp_{tag}_{name[:5]}", Input=half)
                neg.AttributeType = "Point Data"
                neg.ResultArrayName = "negCp"
                neg.Function = "-Cp"
                neg.UpdatePipeline(time=latest)
                d = Show(neg, chart)
                try_set(d, "UseIndexForXAxis", 0)
                try_set(d, "XArrayName", "Points_X")
                try_set(d, "SeriesVisibility", ["negCp"])
                try_set(d, "SeriesColor", ["negCp"] + colour)
                try_set(d, "SeriesLineStyle", ["negCp", "0"])
                try_set(d, "SeriesMarkerStyle", ["negCp", "4"])
                try_set(d, "SeriesMarkerSize", ["negCp", "4"])
                try_set(d, "SeriesLabel", ["negCp", name])
            png_path = os.path.join(OUTPUT_DIR, f"{CASE_NAME()}_cp_{tag}.png")
            SaveScreenshot(png_path, chart, ImageResolution=[1400, 900])
            log(f"Chart saved: {png_path}")
        except Exception as error:  # noqa: BLE001
            log(f"Chart for {tag} skipped ({error}); the CSV was still written")
    if wrote == 0:
        raise RuntimeError("No section cut the aircraft; check CP_STATIONS")
    log("=== SUCCESS ===")


def render_streamlines(view, reader, body, latest, bb):
    """Streamline picture of the flow around the aircraft.

    STREAM_STYLE=showcase (default): dark gradient background, the surface coloured
    by pressure coefficient Cp, thin white streamlines on the surface (wall shear
    stress) and dense 3D streamlines coloured by speed, like CFD marketing images.
    STREAM_STYLE=classic: plain background, flat blue surface.
    """
    showcase = STREAM_STYLE != "classic"
    bx, by, bz = bb[1] - bb[0], bb[3] - bb[2], bb[5] - bb[4]
    cx, cy, cz = (bb[0] + bb[1]) / 2, (bb[2] + bb[3]) / 2, (bb[4] + bb[5]) / 2
    size = max(bx, by, bz)
    u_inf = free_stream_speed()

    view.CameraParallelProjection = 0
    if showcase:
        view.OrientationAxesVisibility = 0
        try_set(view, "UseFXAA", 1)
        if not (try_set(view, "BackgroundColorMode", "Gradient")
                or try_set(view, "UseGradientBackground", 1)):
            log("Gradient background not supported; using a plain background")
        view.Background = [0.02, 0.03, 0.07]      # bottom
        try_set(view, "Background2", [0.22, 0.27, 0.40])   # top
    else:
        view.Background = [0.32, 0.33, 0.40]

    # --- 3D streamlines from a seed grid upstream of the body ----------
    # Seed close around the aircraft so the lines actually bend around it.
    x_seed = bb[0] - 0.3 * size
    half_y = 0.62 * by + 0.03 * size
    half_z = 0.10 * size + 0.5 * bz
    seeds = Plane(registrationName="StreamSeeds")
    seeds.Origin = [x_seed, cy - half_y, cz - half_z]
    seeds.Point1 = [x_seed, cy + half_y, cz - half_z]
    seeds.Point2 = [x_seed, cy - half_y, cz + half_z]
    # About 24 x 6 = 144 lines by default.
    seeds.XResolution = max(3, round((24 if showcase else 18) * STREAM_DENSITY))
    seeds.YResolution = max(2, round((6 if showcase else 5) * STREAM_DENSITY))

    domain = reader.GetDataInformation().GetBounds()
    tracer = StreamTracerWithCustomSource(
        registrationName="Streamlines", Input=reader, SeedSource=seeds)
    tracer.Vectors = ["POINTS", "U"]
    tracer.IntegrationDirection = "FORWARD"
    tracer.MaximumStreamlineLength = min(domain[1] - domain[0], 3.0 * size)
    tracer.UpdatePipeline(time=latest)

    tubes = Tube(registrationName="StreamTubes", Input=tracer)
    tubes.Radius = (0.0020 if showcase else 0.0030) * size * STREAM_THICKNESS
    tubes.UpdatePipeline(time=latest)
    tube_display = Show(tubes, view)
    ColorBy(tube_display, ("POINTS", "U", "Magnitude"))
    lut = GetColorTransferFunction("U")
    pick_preset(lut)
    if showcase and u_inf:
        lut.RescaleTransferFunction(0.8 * u_inf, 1.3 * u_inf)
        lut.AutomaticRescaleRangeMode = "Never"
    else:
        tube_display.RescaleTransferFunctionToDataRange(True, False)
    tube_display.SetScalarBarVisibility(view, True)
    bar = GetScalarBar(lut, view)
    bar.Title = "Velocity [m/s]"
    bar.ComponentTitle = ""
    place_bar(bar, "Lower Left Corner")

    # --- Aircraft surface ----------------------------------------------
    surface_input = body
    cp_ok = False
    if showcase and u_inf:
        try:
            names = list(body.PointData.keys())
            if "p" in names:
                surface_input = Calculator(registrationName="Cp", Input=body)
                surface_input.AttributeType = "Point Data"
                surface_input.ResultArrayName = "Cp"
                # p is kinematic (p/rho), so Cp = p / (0.5 U_inf^2)
                surface_input.Function = f"p/{0.5 * u_inf * u_inf}"
                surface_input.UpdatePipeline(time=latest)
                cp_ok = True
        except Exception as error:  # noqa: BLE001
            log(f"Cp surface colouring skipped: {error}")

    body_display = Show(surface_input, view)
    body_display.Representation = "Surface"
    if cp_ok:
        ColorBy(body_display, ("POINTS", "Cp"))
        cp_lut = GetColorTransferFunction("Cp")
        pick_preset(cp_lut)
        cp_lut.RescaleTransferFunction(-1.2, 1.0)
        cp_lut.AutomaticRescaleRangeMode = "Never"
        body_display.SetScalarBarVisibility(view, True)
        cp_bar = GetScalarBar(cp_lut, view)
        cp_bar.Title = "Pressure coefficient Cp"
        cp_bar.ComponentTitle = ""
        place_bar(cp_bar, "Lower Right Corner")
    else:
        ColorBy(body_display, None)
        body_display.AmbientColor = [0.10, 0.18, 0.55]
        body_display.DiffuseColor = [0.10, 0.18, 0.55]
    try_set(body_display, "Specular", 0.4)

    # --- Surface streamlines from the wall shear stress ----------------
    try:
        names = list(body.PointData.keys())
    except Exception:
        names = []
    if "wallShearStress" in names:
        try:
            mask = MaskPoints(registrationName="SurfaceSeeds", Input=body)
            mask.OnRatio = 1
            mask.MaximumNumberofPoints = round((2500 if showcase else 2000) * STREAM_DENSITY)
            mask.RandomSampling = 1
            mask.GenerateVertices = 1
            mask.SingleVertexPerCell = 0
            surface = StreamTracerWithCustomSource(
                registrationName="SurfaceStreamlines", Input=body, SeedSource=mask)
            surface.Vectors = ["POINTS", "wallShearStress"]
            surface.IntegrationDirection = "BOTH"
            surface.MaximumStreamlineLength = 1.5 * size
            surface.UpdatePipeline(time=latest)
            s_display = Show(surface, view)
            s_display.LineWidth = 1.2
            s_display.RenderLinesAsTubes = 1
            if showcase:
                ColorBy(s_display, None)
                s_display.AmbientColor = [1.0, 1.0, 1.0]
                s_display.DiffuseColor = [1.0, 1.0, 1.0]
                try_set(s_display, "Opacity", 0.55)
            else:
                ColorBy(s_display, ("POINTS", "wallShearStress", "Magnitude"))
                wss_lut = GetColorTransferFunction("wallShearStress")
                pick_preset(wss_lut)
                s_display.RescaleTransferFunctionToDataRange(True, False)
                s_display.SetScalarBarVisibility(view, False)
            log("Surface streamlines added")
        except Exception as error:  # noqa: BLE001
            log(f"Surface streamlines skipped: {error}")
    else:
        log("No wallShearStress field found; run the solver step again to write it. "
            "Showing the 3D streamlines only.")

    # --- Camera: raised, front-left three-quarter view -----------------
    Render(view)
    d = 2.2 * size
    fx, fy, fz = cx + 0.25 * bx, cy, cz
    view.CameraFocalPoint = [fx, fy, fz]
    view.CameraPosition = [fx - 0.7 * d, fy - 0.9 * d, fz + 1.1 * d]
    view.CameraViewUp = [0, 0, 1]
    Render(view)
    out = os.path.join(OUTPUT_DIR, f"{CASE_NAME()}_streamlines.png")
    SaveScreenshot(out, view, ImageResolution=[IMAGE_WIDTH, IMAGE_HEIGHT])
    log(f"Screenshot saved: {out}")
    log("=== SUCCESS ===")


def main():
    log("=== ParaView CFD visualization ===")

    if not os.path.exists(CASE_FILE):
        raise FileNotFoundError(f"OpenFOAM case not found: {CASE_FILE}")
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    axis = SLICE_AXIS if SLICE_AXIS in ("x", "y", "z") else "z"
    if axis != SLICE_AXIS:
        log(f"Unknown SLICE_AXIS '{SLICE_AXIS}', using z")
    field = FIELD if FIELD in ("U", "p", "psurf", "streamlines", "cp_top", "cp_bottom", "cpplot") else "U"
    if field != FIELD:
        log(f"Unknown FIELD '{FIELD}', using U")

    # ---- Volume data -------------------------------------------------
    reader = OpenFOAMReader(registrationName="AircraftCFD", FileName=CASE_FILE)
    reader.MeshRegions = ["internalMesh"]
    reader.CellArrays = ["U", "p"]
    reader.UpdatePipeline()
    latest = latest_time_of(reader)
    log(f"Latest timestep: {latest}")
    reader.UpdatePipeline(time=latest)

    # ---- Aircraft surface (optional but wanted for context/psurf) ----
    body = None
    try:
        region = find_body_region(reader)
        if region:
            body = OpenFOAMReader(registrationName="AircraftSurface", FileName=CASE_FILE)
            body.MeshRegions = [region]
            try:
                body.UpdatePipelineInformation()
                available = list(body.CellArrays.Available)
            except Exception:
                available = []
            wanted = [a for a in ("p", "wallShearStress") if a in available] or ["p"]
            body.CellArrays = wanted
            body.UpdatePipeline(time=latest)
            log(f"Aircraft surface region: {region}")
        else:
            log("Aircraft surface region not found; showing the volume only")
    except Exception as error:  # noqa: BLE001
        body = None
        log(f"Could not load aircraft surface: {error}")

    needs_body = ("psurf", "streamlines", "cp_top", "cp_bottom", "cpplot")
    if field in needs_body and body is None:
        raise RuntimeError(f"{field} needs the aircraft surface, which could not be loaded")

    # ---- View --------------------------------------------------------
    view = GetActiveViewOrCreate("RenderView")
    view.ViewSize = [IMAGE_WIDTH, IMAGE_HEIGHT]
    view.Background = [0.08, 0.09, 0.13]
    view.UseColorPaletteForBackground = 0

    # Use the latest solution for every pipeline object and the screenshot.
    scene = GetAnimationScene()
    scene.UpdateAnimationUsingDataTimeSteps()
    scene.AnimationTime = latest
    view.ViewTime = latest

    # Body bounds (for framing)
    if body is not None:
        bb = body.GetDataInformation().GetBounds()
    else:
        bb = reader.GetDataInformation().GetBounds()
    cx, cy, cz = [(bb[0] + bb[1]) / 2, (bb[2] + bb[3]) / 2, (bb[4] + bb[5]) / 2]
    bx, by, bz = bb[1] - bb[0], bb[3] - bb[2], bb[5] - bb[4]
    size = max(bx, by, bz)

    # ---- Surface pressure view --------------------------------------
    if field == "psurf":
        display = Show(body, view)
        display.Representation = "Surface"
        ColorBy(display, ("CELLS", "p"))
        lut = GetColorTransferFunction("p")
        lut.ApplyPreset("Cool to Warm", True)
        display.RescaleTransferFunctionToDataRange(True, False)
        display.SetScalarBarVisibility(view, True)
        bar = GetScalarBar(lut, view)
        bar.Title = "Surface kinematic pressure p/rho [m^2/s^2]"
        bar.ComponentTitle = ""

        Render(view)
        view.CameraParallelProjection = 0
        d = 2.2 * size
        view.CameraFocalPoint = [cx, cy, cz]
        view.CameraPosition = [cx - d, cy - 1.2 * d, cz + 0.8 * d]
        view.CameraViewUp = [0, 0, 1]
        view.ResetCamera()
        Render()
        out = os.path.join(OUTPUT_DIR, f"{CASE_NAME()}_psurf.png")
        SaveScreenshot(out, view, ImageResolution=[IMAGE_WIDTH, IMAGE_HEIGHT])
        log(f"Screenshot saved: {out}")
        log("=== SUCCESS ===")
        return

    # ---- Pressure coefficient views (need the free-stream speed) -----
    u_inf = free_stream_speed()
    if field in ("cp_top", "cp_bottom", "cpplot"):
        if not u_inf:
            raise RuntimeError(
                "Could not read magUInf from the case's system/controlDict; "
                "needed to compute Cp")
        if field == "cpplot":
            export_cp_sections(body, latest, bb, u_inf)
        else:
            render_cp_surface(view, body, latest, bb, u_inf, field.split("_")[1])
        return

    # ---- Streamlines view (3D streamlines + surface streamlines) -----
    if field == "streamlines":
        render_streamlines(view, reader, body, latest, bb)
        return

    # ---- Slice view -------------------------------------------------
    slice_filter = Slice(registrationName="FlowSlice", Input=reader)
    slice_filter.SliceType = "Plane"
    slice_filter.SliceType.Normal = {"x": [1, 0, 0], "y": [0, 1, 0], "z": [0, 0, 1]}[axis]
    axis_index = {"x": 0, "y": 1, "z": 2}[axis]
    origin = [0.0, 0.0, 0.0]
    origin[axis_index] = ((cx, cy, cz)[axis_index]
                          + SLICE_POS * (bx, by, bz)[axis_index] / 2.0)
    slice_filter.SliceType.Origin = origin
    slice_filter.UpdatePipeline(time=latest)
    if SLICE_POS != 0:
        log(f"Slice plane {axis} = {origin[axis_index]:.4g} m")

    shown = slice_filter
    cp_mode = False
    if field == "p" and u_inf:
        try:
            shown = make_cp(slice_filter, u_inf, "Cell Data")
            shown.UpdatePipeline(time=latest)
            cp_mode = True
        except Exception as error:  # noqa: BLE001
            shown = slice_filter
            log(f"Cp slice skipped ({error}); showing kinematic pressure")

    display = Show(shown, view)
    display.Representation = "Surface"

    if cp_mode:
        ColorBy(display, ("CELLS", "Cp"))
        lut = GetColorTransferFunction("Cp")
        title = "Pressure coefficient Cp"
        style_cp_lut(lut)
    elif field == "p":
        ColorBy(display, ("CELLS", "p"))
        lut = GetColorTransferFunction("p")
        title = "Kinematic pressure p/rho [m^2/s^2]"
        pick_preset(lut)
        display.RescaleTransferFunctionToDataRange(True, False)
    else:
        ColorBy(display, ("CELLS", "U", "Magnitude"))
        lut = GetColorTransferFunction("U")
        title = "Velocity magnitude [m/s]"
        pick_preset(lut)
        if u_inf:
            # Same fixed scale on every velocity image so they can be compared.
            lut.RescaleTransferFunction(0.0, 1.35 * u_inf)
            lut.AutomaticRescaleRangeMode = "Never"
        else:
            display.RescaleTransferFunctionToDataRange(True, False)
    display.LookupTable = lut
    display.SetScalarBarVisibility(view, True)
    bar = GetScalarBar(lut, view)
    bar.Title = title
    bar.ComponentTitle = ""

    if body is not None:
        body_display = Show(body, view)
        body_display.Representation = "Surface"
        ColorBy(body_display, None)
        body_display.AmbientColor = [0.15, 0.15, 0.15]
        body_display.DiffuseColor = [0.15, 0.15, 0.15]

    # ---- Camera ------------------------------------------------------
    # paraview.simple resets the camera on the first Render(). Do that now, so the
    # framing below is not overwritten by the later screenshot render.
    Render(view)
    view.CameraParallelProjection = 1
    if axis == "z":      # top view: X right, Y up
        view.CameraFocalPoint = [cx + 0.8 * bx, cy, 0]
        view.CameraPosition = [cx + 0.8 * bx, cy, 100 * size]
        view.CameraViewUp = [0, 1, 0]
        horiz, vert = bx, by
    elif axis == "y":    # side view: X right, Z up
        view.CameraFocalPoint = [cx + 0.8 * bx, 0, cz]
        view.CameraPosition = [cx + 0.8 * bx, -100 * size, cz]
        view.CameraViewUp = [0, 0, 1]
        horiz, vert = bx, bz
    else:                # front view along X: Y right, Z up
        view.CameraFocalPoint = [0, cy, cz]
        view.CameraPosition = [-100 * size, cy, cz]
        view.CameraViewUp = [0, 0, 1]
        horiz, vert = by, bz

    if ZOOM == "full":
        view.ResetCamera()
    else:
        # Show about 3 body-widths horizontally; keep the aspect ratio.
        half_h = max(vert * 1.2, horiz * 3.0 / ASPECT / 2.0, 0.25 * size)
        view.CameraParallelScale = half_h

    Render(view)
    pos_tag = "" if SLICE_POS == 0 else f"{SLICE_POS:g}"
    out = os.path.join(OUTPUT_DIR, f"{CASE_NAME()}_{field}_{axis}{pos_tag}.png")
    SaveScreenshot(out, view, ImageResolution=[IMAGE_WIDTH, IMAGE_HEIGHT])
    log(f"Screenshot saved: {out}")
    log("=== SUCCESS ===")


def CASE_NAME():
    # .../results/<case>/case.foam -> <case>
    return os.path.basename(os.path.dirname(CASE_FILE)) or "aircraft"


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        log(f"ERROR: {error}")
        raise
