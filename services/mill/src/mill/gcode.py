"""Drill and mill G-code for a GRBL hobby mill.

Coordinates: X0 Y0 is the lower left corner of the panel (``MillProfile.offset_*`` shifts it), copper side up,
Z0 is the panel surface. With positioning marks X0 Y0 is the centre of the mark that lies at the lower left (the
offset is chosen accordingly, see :func:`origin_of_marks`). One program per tool so the tool can be changed by hand
between the programs.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace

from shapely.geometry import MultiPolygon, Polygon

from .common import Problem
from .profiles import MillProfile, Panel
from .tools import Tool, ToolLibrary, load_tools

Point = tuple[float, float]
#: Hole diameters of the drill mapping match the diameters of the board this closely.
MAP_TOLERANCE_MM = 0.005
#: A board shape: the outer polygon and the polygons of cutouts.
Shape = tuple[list[Point], list[list[Point]]]
#: Speed of the rapid moves (G0) assumed for the time estimate, in mm/min. GRBL uses ``$110`` to ``$112``, 1500 is
#: typical for a hobby mill (the 3D simulation of the frontend assumes the same).
RAPID_MM_MIN = 1500.0


@dataclass(frozen=True)
class Placement:
    """A board on the panel: lower left corner, size and holes (relative to the board's lower left corner)."""

    x_mm: float
    y_mm: float
    width_mm: float
    height_mm: float
    #: ``(x, y, diameter)`` of every hole.
    holes: list[tuple[float, float, float]]
    #: Real shape (outer polygon and cutouts) relative to the lower left corner; ``None`` means the rectangle.
    contour: Shape | None = None
    #: Further boards of the same file (a file can hold several boards, each with its own outline).
    others: tuple[Shape, ...] = ()

    def shapes(self) -> list[Shape]:
        if self.contour is not None:
            return [self.contour, *self.others]
        w, h = self.width_mm, self.height_mm
        return [([(0.0, 0.0), (w, 0.0), (w, h), (0.0, h)], [])]


@dataclass(frozen=True)
class Program:
    """G-code for one tool."""

    filename: str
    title: str
    code: str
    holes: int = 0
    outlines: int = 0
    tool: str = ""


@dataclass(frozen=True)
class Layout:
    """Everything the programs and the preview need, in machine coordinates."""

    #: Holes by diameter.
    holes: dict[float, list[Point]]
    #: Board shapes.
    outlines: list[Shape]


class _Frame:
    """Panel coordinates (copper side up after turning the panel) to machine coordinates."""

    def __init__(self, panel: Panel, mill: MillProfile) -> None:
        self.panel = panel
        self.mill = mill

    def point(self, x: float, y: float) -> Point:
        if self.mill.flip == "x":
            x = self.panel.width_mm - x
        elif self.mill.flip == "y":
            y = self.panel.height_mm - y
        return x + self.mill.offset_x_mm, y + self.mill.offset_y_mm


#: A hole counts as the same as a cutout of the outline when centre and diameter agree this closely, in mm.
SAME_HOLE_MM = 0.15


def _is_cutout(x: float, y: float, diameter: float, cutouts: list[list[Point]]) -> bool:
    """Whether the hole is already a cutout of the outline (a mounting hole drawn on Edge.Cuts and drilled)."""
    for cutout in cutouts:
        polygon = Polygon(cutout)
        centre = polygon.centroid
        equivalent = 2 * math.sqrt(polygon.area / math.pi)
        if math.hypot(centre.x - x, centre.y - y) <= SAME_HOLE_MM and abs(equivalent - diameter) <= SAME_HOLE_MM:
            return True
    return False


def build_layout(placements: list[Placement], panel: Panel, mill: MillProfile) -> Layout:
    frame = _Frame(panel, mill)
    holes: dict[float, list[Point]] = {}
    outlines: list[Shape] = []
    for placement in placements:

        def move(points: list[Point], p: Placement = placement) -> list[Point]:
            return [frame.point(p.x_mm + x, p.y_mm + y) for x, y in points]

        shapes = placement.shapes()
        outlines += [(move(outer), [move(cutout) for cutout in cutouts]) for outer, cutouts in shapes]
        cutouts = [cutout for _, cutouts in shapes for cutout in cutouts]
        for x, y, diameter in placement.holes:
            if _is_cutout(x, y, diameter, cutouts):
                continue  # the outline is milled around it already, a second pass would only cut the same circle again
            holes.setdefault(diameter, []).append(frame.point(placement.x_mm + x, placement.y_mm + y))
    return Layout(holes, outlines)


def _nearest_order(points: list[Point]) -> list[Point]:
    """Greedy nearest neighbour order starting at the machine origin, saves travel moves."""
    remaining = list(points)
    ordered: list[Point] = []
    x, y = 0.0, 0.0
    while remaining:
        nearest = min(range(len(remaining)), key=lambda i: (remaining[i][0] - x) ** 2 + (remaining[i][1] - y) ** 2)
        x, y = remaining.pop(nearest)
        ordered.append((x, y))
    return ordered


class _Writer:
    def __init__(
        self, title: str, mill: MillProfile, tool: Tool, tool_message: str, second_mark: Point | None = None
    ) -> None:
        if tool.spindle_rpm > mill.max_spindle_rpm:
            raise Problem(
                422,
                "mill.spindle_too_fast",
                f"{tool.label} asks for {tool.spindle_rpm} rpm, the machine allows {mill.max_spindle_rpm} rpm.",
            )
        self.mill = mill
        self.tool = tool
        self.z = mill.safe_z_mm
        if second_mark is None:
            zero = "(GRBL, X0 Y0 = lower left corner of the panel, copper side up, Z0 = panel surface)"
        else:
            zero = "(GRBL, X0 Y0 = centre of the lower left positioning mark, copper side up, Z0 = panel surface)"
        self.lines = [
            f"({title})",
            zero,
            *(
                [f"(Second positioning mark, upper right: X{second_mark[0]:.3f} Y{second_mark[1]:.3f})"]
                if second_mark
                else []
            ),
            "G21 G90 G17 G94",
            # tool change position: spindle off, up, to X0 Y0, then wait (M0) until the user resumes
            "M5",
            f"G0 Z{mill.tool_change_z_mm:.3f}",
            "G0 X0.000 Y0.000",
            f"(MSG, {tool_message}, then resume)",
            "M0",
            f"G0 Z{mill.safe_z_mm:g}",
            f"M3 S{tool.spindle_rpm}",
            f"G4 P{mill.spindle_spinup_s:g}",
        ]

    def add(self, line: str) -> None:
        self.lines.append(line)

    def up(self, z: float | None = None) -> None:
        z = self.mill.safe_z_mm if z is None else z
        self.add(f"G0 Z{z:.3f}")
        self.z = z

    def rapid(self, x: float, y: float) -> None:
        if self.z != self.mill.safe_z_mm:
            self.up()
        self.add(f"G0 X{x:.3f} Y{y:.3f}")

    def down(self, z: float, feed: float) -> None:
        self.add(f"G1 Z{z:.3f} F{feed:g}")
        self.z = z

    def line(self, x: float, y: float, feed: float) -> None:
        self.add(f"G1 X{x:.3f} Y{y:.3f} F{feed:g}")

    def finish(self) -> str:
        # park at the tool change position: up, to X0 Y0 (lower left corner of the panel), spindle off
        self.up(self.mill.tool_change_z_mm)
        self.add("G0 X0.000 Y0.000")
        self.add("M5")
        self.add("M30")
        return "\n".join(self.lines) + "\n"


def _drill(writer: _Writer, holes: list[Point], panel: Panel, mill: MillProfile) -> None:
    tool = writer.tool
    depth = panel.thickness_mm + mill.drill_overshoot_mm
    for x, y in _nearest_order(holes):
        writer.rapid(x, y)
        writer.up(1.0)
        reached = 0.0
        while reached < depth:
            reached = min(reached + tool.peck_mm, depth) if tool.peck_mm > 0 else depth
            writer.down(-reached, tool.plunge_feed)
            writer.up(1.0)
            if reached < depth:
                writer.add(f"G0 Z{-reached + 0.3:.3f}")
        writer.up()


def _mill_hole(writer: _Writer, x: float, y: float, diameter: float, panel: Panel, mill: MillProfile) -> None:
    """Circle a hole out with the end mill (path inside the hole edge)."""
    tool = writer.tool
    radius = (diameter - tool.diameter_mm) / 2
    depth = panel.thickness_mm + mill.mill_overshoot_mm
    writer.rapid(x + radius, y)
    writer.up(0.5)
    z = 0.0
    while z < depth:
        z = min(z + tool.step_down_mm, depth)
        writer.down(-z, tool.plunge_feed)
        writer.add(f"G3 X{x + radius:.3f} Y{y:.3f} I{-radius:.3f} J0 F{tool.feed:g}")
    writer.up()


def _area(points: list[Point]) -> float:
    """Signed area, positive when the points run counter-clockwise."""
    return sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1], strict=True)) / 2


def _closed_path(points: list[Point], counter_clockwise: bool) -> list[Point]:
    """Closed path (last point = first) in the wanted direction, starting at the lowest, then leftmost point."""
    ring = list(points[:-1] if points[0] == points[-1] else points)
    if (_area(ring) > 0) != counter_clockwise:
        ring.reverse()
    start = min(range(len(ring)), key=lambda i: (ring[i][1], ring[i][0]))
    ring = ring[start:] + ring[:start]
    return ring + [ring[0]]


def _polygons(geometry: object) -> list[Polygon]:
    if isinstance(geometry, Polygon):
        return [geometry] if not geometry.is_empty else []
    if isinstance(geometry, MultiPolygon):
        return list(geometry.geoms)
    return []


def tool_paths(shape: Shape, radius: float) -> list[tuple[list[Point], bool]]:
    """Paths of the tool centre for one board: first the cutouts (inside, clockwise), last the outer contour
    (outside, counter-clockwise, climb milling). The flag says whether tabs hold the piece in place.
    """
    paths: list[tuple[list[Point], bool]] = []
    outer, cutouts = shape
    for cutout in cutouts:
        pieces = _polygons(Polygon(cutout).buffer(-radius, join_style="mitre"))
        if not pieces:
            raise Problem(422, "mill.cutout_too_small", "A cutout in the board outline is too small for the end mill.")
        paths += [(_closed_path(list(piece.exterior.coords)[:-1], False), False) for piece in pieces]
    polygon = Polygon(outer)
    if not polygon.is_valid:
        polygon = polygon.buffer(0)
    grown = max(_polygons(polygon.buffer(radius, join_style="mitre")), key=lambda p: p.area)
    paths.append((_closed_path(list(grown.exterior.coords)[:-1], True), True))
    return paths


def _sections(path: list[Point], mill: MillProfile, with_tabs: bool) -> list[tuple[float, float, float, float, bool]]:
    """Pieces of the path as ``(x0, y0, x1, y1, is_tab)``. A tab sits in the middle of every straight side that is
    at least three tab widths long; a path without two such sides (a circle) gets tabs spread over its length.
    """
    width = mill.tab_width_mm
    segments = list(zip(path, path[1:], strict=False))
    lengths = [math.hypot(bx - ax, by - ay) for (ax, ay), (bx, by) in segments]
    tabs: dict[int, list[tuple[float, float]]] = {}
    if with_tabs and mill.tabs:
        for index, length in enumerate(lengths):
            if length >= 3 * width:
                tabs[index] = [(length / 2 - width / 2, length / 2 + width / 2)]
        total = sum(lengths)
        if len(tabs) < 2:
            count = 4 if total >= 12 * width else 2 if total >= 6 * width else 0
            tabs = {}
            for k in range(count):
                centre = total * (k + 0.5) / count
                first, last = centre - width / 2, centre + width / 2
                start = 0.0
                for index, length in enumerate(lengths):
                    low, high = max(first, start), min(last, start + length)
                    if low < high:
                        # snap to the ends of the side so that sections join up exactly
                        local = (
                            0.0 if low - start < 1e-9 else low - start,
                            length if start + length - high < 1e-9 else high - start,
                        )
                        tabs.setdefault(index, []).append(local)
                    start += length
    sections: list[tuple[float, float, float, float, bool]] = []
    for index, ((ax, ay), (bx, by)) in enumerate(segments):
        length = lengths[index]
        ranges = sorted(tabs.get(index, []))
        if not ranges or length <= 0:
            sections.append((ax, ay, bx, by, False))
            continue
        dx, dy = (bx - ax) / length, (by - ay) / length
        cuts = [0.0]
        for low, high in ranges:
            cuts += [low, high]
        cuts.append(length)
        for s0, s1 in zip(cuts, cuts[1:], strict=False):
            if s1 <= s0:
                continue
            is_tab = any(low <= (s0 + s1) / 2 <= high for low, high in ranges)
            p0 = (ax, ay) if s0 == 0.0 else (ax + dx * s0, ay + dy * s0)
            p1 = (bx, by) if s1 == length else (ax + dx * s1, ay + dy * s1)
            sections.append((p0[0], p0[1], p1[0], p1[1], is_tab))
    return sections


def _mill_outline(writer: _Writer, path: list[Point], with_tabs: bool, panel: Panel, mill: MillProfile) -> None:
    """Walk along a tool path (see ``tool_paths``), with tabs if asked for."""
    tool = writer.tool
    depth = panel.thickness_mm + mill.mill_overshoot_mm
    tab_z = -(panel.thickness_mm - mill.tab_height_mm)
    sections = _sections(path, mill, with_tabs)
    writer.rapid(*path[0])
    writer.up(0.5)
    z = 0.0
    while z < depth:
        z = min(z + tool.step_down_mm, depth)
        writer.down(-z, tool.plunge_feed)
        for _ax, _ay, bx, by, is_tab in sections:
            target = max(-z, tab_z) if is_tab else -z
            if abs(writer.z - target) > 1e-6:
                writer.down(target, tool.plunge_feed)
            writer.line(bx, by, tool.feed)
    writer.up()


def origin_of_marks(panel: Panel, mill: MillProfile, marks: list[Point]) -> tuple[MillProfile, Point]:
    """Use the lower left of two positioning marks (panel coordinates of their centres) as X0 Y0.

    Returns the mill profile with the panel offset moved so that this mark is the origin, and the position of the other
    mark relative to it. Raises ``mill.invalid_marks`` if the marks do not stand diagonally opposite.
    """
    frame = _Frame(panel, mill)
    first, second = sorted((frame.point(x, y) for x, y in marks), key=lambda p: p[0] + p[1])
    dx, dy = second[0] - first[0], second[1] - first[1]
    if dx < 1.0 or dy < 1.0:
        raise Problem(
            422, "mill.invalid_marks", "The two positioning marks must stand diagonally opposite, at least 1 mm apart."
        )
    shifted = replace(mill, offset_x_mm=mill.offset_x_mm - first[0], offset_y_mm=mill.offset_y_mm - first[1])
    return shifted, (dx, dy)


def _mapped_drill(tools: ToolLibrary, drill_map: dict[float, float] | None, diameter: float) -> Tool | None:
    """The drill the user chose for holes of this diameter, ``None`` when nothing is mapped for it."""
    for hole, wanted in (drill_map or {}).items():
        if abs(hole - diameter) <= MAP_TOLERANCE_MM:
            drill = tools.find_drill(wanted)
            if drill is None:
                sizes = ", ".join(f"{t.diameter_mm:g}" for t in tools.drills())
                raise Problem(
                    422,
                    "mill.invalid_drill_map",
                    f"No {wanted:g} mm drill in the library for the holes of {diameter:g} mm (drills: {sizes} mm).",
                )
            return drill
    return None


def generate(
    placements: list[Placement],
    panel: Panel,
    mill: MillProfile,
    tools: ToolLibrary | None = None,
    second_mark: Point | None = None,
    drill_map: dict[float, float] | None = None,
) -> list[Program]:
    """Programs in tool order: one per drill bit, then one per end mill (large holes and outlines).

    ``second_mark`` (from :func:`origin_of_marks`) is named in the program headers. ``drill_map`` says which drill
    (by diameter) is used for holes without a drill of their own size: ``{hole diameter: drill diameter}``."""
    tools = tools or load_tools()
    layout = build_layout(placements, panel, mill)
    outline_tool = tools.endmill(mill.outline_endmill_mm)
    drilled: dict[str, tuple[Tool, list[Point]]] = {}
    borrowed: dict[str, dict[float, int]] = {}  # drill id -> hole diameter -> holes drilled with it in place of its own
    milled: dict[str, tuple[Tool, dict[float, list[Point]]]] = {outline_tool.id: (outline_tool, {})}
    for diameter in sorted(layout.holes):
        holes = layout.holes[diameter]
        drill = tools.find_drill(diameter)
        mapped = _mapped_drill(tools, drill_map, diameter) if drill is None else None
        chosen = drill or mapped
        if chosen is not None:
            drilled.setdefault(chosen.id, (chosen, []))[1].extend(holes)
            if mapped is not None:
                borrowed.setdefault(mapped.id, {})[diameter] = len(holes)
        elif diameter > tools.largest_drill():
            cutter = tools.mill_for_hole(diameter, outline_tool.diameter_mm)
            milled.setdefault(cutter.id, (cutter, {}))[1][diameter] = holes
        else:
            sizes = ", ".join(f"{t.diameter_mm:g}" for t in tools.drills())
            raise Problem(
                422, "mill.no_drill", f"No drill for a {diameter:g} mm hole (drills in the library: {sizes} mm)."
            )

    programs: list[Program] = []
    for drill, holes in sorted(drilled.values(), key=lambda entry: entry[0].diameter_mm):
        title = f"Drill {drill.diameter_mm:.1f} mm, {len(holes)} holes"
        for diameter, count in sorted(borrowed.get(drill.id, {}).items()):
            title += f" ({count} of them for holes of {diameter:g} mm)"
        message = f"Insert the {drill.diameter_mm:.1f} mm drill and set Z0 to the panel surface"
        writer = _Writer(title, mill, drill, message, second_mark)
        _drill(writer, holes, panel, mill)
        name = f"{len(programs) + 1}_drill_{drill.diameter_mm:.1f}mm.nc"
        programs.append(Program(name, title, writer.finish(), holes=len(holes), tool=drill.id))

    for cutter, by_diameter in milled.values():
        is_outline = cutter.id == outline_tool.id
        scope = "large holes and outlines" if is_outline else "large holes"
        title = f"Mill with {cutter.diameter_mm:.1f} mm end mill: {scope}"
        message = f"Insert the {cutter.diameter_mm:.1f} mm end mill and set Z0 to the panel surface"
        writer = _Writer(title, mill, cutter, message, second_mark)
        for diameter, holes in by_diameter.items():
            for x, y in _nearest_order(holes):
                _mill_hole(writer, x, y, diameter, panel, mill)
        if is_outline:
            for shape in layout.outlines:
                for path, with_tabs in tool_paths(shape, cutter.diameter_mm / 2):
                    _mill_outline(writer, path, with_tabs, panel, mill)
        name = f"{len(programs) + 1}_mill_{cutter.diameter_mm:.1f}mm.nc"
        programs.append(
            Program(
                name,
                title,
                writer.finish(),
                holes=sum(len(h) for h in by_diameter.values()),
                outlines=len(layout.outlines) if is_outline else 0,
                tool=cutter.id,
            )
        )
    return programs


#: File name of the program with all tools one after the other.
COMBINED_NAME = "all_programs.nc"


def combine(programs: list[Program]) -> str:
    """All programs one after the other in one file.

    Every program already starts at the tool change position with the spindle off and waits there (``M0``) until the
    tool is inserted and Z0 is set, and parks there at its end. The programs are therefore joined as they are; only the
    program end (``M30``) of all but the last one is left out, so the sender runs on to the next tool."""
    total = len(programs)
    lines = [
        f"(PCBHomeFab: all {total} programs in one file, a pause for every tool change)",
        *(f"({index}: {program.title})" for index, program in enumerate(programs, start=1)),
    ]
    for index, program in enumerate(programs, start=1):
        body = program.code.rstrip("\n").split("\n")
        if index < total and body[-1] == "M30":
            body = body[:-1]
        lines += ["", f"(--- Program {index} of {total}: {program.title} ---)", *body]
    return "\n".join(lines) + "\n"


def preview_svg(placements: list[Placement], panel: Panel, mill: MillProfile, scale: float = 5.0) -> str:
    """Panel, board outlines and holes (coloured by diameter) as SVG, as the panel lies on the mill bed."""
    layout = build_layout(placements, panel, mill)
    colors = ["#ffd60a", "#00b4d8", "#ffffff", "#ff006e"]
    by_diameter = {d: colors[i % len(colors)] for i, d in enumerate(sorted(layout.holes))}
    height = panel.height_mm

    def sx(x: float) -> float:
        return (x - mill.offset_x_mm) * scale

    def sy(y: float) -> float:
        return (height - (y - mill.offset_y_mm)) * scale

    parts = [
        f'<rect x="0" y="0" width="{panel.width_mm * scale}" height="{height * scale}" fill="#c9a06a" stroke="black"/>'
    ]
    for outer, cutouts in layout.outlines:
        xs, ys = [x for x, _ in outer], [y for _, y in outer]
        x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
        if not cutouts and len(outer) == 4 and abs(abs(_area(outer)) - (x1 - x0) * (y1 - y0)) < 1e-6:
            parts.append(
                f'<rect x="{sx(x0)}" y="{sy(y1)}" width="{(x1 - x0) * scale}" height="{(y1 - y0) * scale}" '
                'fill="#2d6a4f" stroke="#d00000" stroke-width="1"/>'
            )
            continue
        rings = [outer, *cutouts]
        data = " ".join("M" + " L".join(f"{sx(x):.2f} {sy(y):.2f}" for x, y in ring) + " Z" for ring in rings)
        parts.append(f'<path d="{data}" fill-rule="evenodd" fill="#2d6a4f" stroke="#d00000" stroke-width="1"/>')
    for diameter, points in layout.holes.items():
        for x, y in points:
            radius = max(diameter * scale / 2, 1.2)
            parts.append(f'<circle cx="{sx(x)}" cy="{sy(y)}" r="{radius}" fill="{by_diameter[diameter]}"/>')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{panel.width_mm * scale}" height="{height * scale}" '
        f'viewBox="0 0 {panel.width_mm * scale} {height * scale}">' + "".join(parts) + "</svg>"
    )


_WORD = re.compile(r"([GXYZIJFP])(-?\d+(?:\.\d+)?)")


def estimate_seconds(code: str, rapid_mm_min: float = RAPID_MM_MIN) -> float:
    """How long a program runs, in seconds: the moves at their feed rates plus the waiting time of ``G4``.

    The pause at ``M0`` (tool change, setting Z0 by hand) is not counted, and neither is the acceleration of the
    machine, so the real time is somewhat longer.
    """
    x = y = z = 0.0
    feed = rapid_mm_min
    mode = 0
    seconds = 0.0
    for line in code.splitlines():
        if line.startswith("("):
            continue
        words = {letter: float(number) for letter, number in _WORD.findall(line)}
        if "G" in words and words["G"] in (0, 1, 2, 3, 4):
            mode = int(words["G"])
        if mode == 4 and "P" in words:
            seconds += words["P"]
            continue
        if "F" in words:
            feed = words["F"]
        if not any(axis in words for axis in "XYZ") or mode not in (0, 1, 2, 3):
            continue
        nx, ny, nz = words.get("X", x), words.get("Y", y), words.get("Z", z)
        if mode in (2, 3):
            centre_x, centre_y = x + words.get("I", 0.0), y + words.get("J", 0.0)
            radius = math.hypot(x - centre_x, y - centre_y)
            first = math.atan2(y - centre_y, x - centre_x)
            last = math.atan2(ny - centre_y, nx - centre_x)
            sweep = (first - last) % math.tau if mode == 2 else (last - first) % math.tau
            if sweep == 0:
                sweep = math.tau  # the start is the end: a full circle
            length = math.hypot(radius * sweep, nz - z)
        else:
            length = math.dist((x, y, z), (nx, ny, nz))
        speed = rapid_mm_min if mode == 0 else feed
        seconds += length / speed * 60 if speed > 0 else 0.0
        x, y, z = nx, ny, nz
    return seconds
