from pathlib import Path
import socket

import apogee
import numpy as np
import rerun as rr
from rerun.experimental import ViewerClient

from .rerun_blueprint import build_blueprint
from .rerun_paths import (
    metadata_child,
    world_entity,
    world_trajectory,
    world_vector,
)
from .telemetry_catalog import (
    SCALAR_SOURCE,
    TEXT_SOURCE,
    TIME_UNIT_TO_SECONDS,
    VECTOR_SOURCE,
    build_telemetry_catalog,
)


APPLICATION_ID = "apogee"
METERS_TO_KILOMETERS = 1.0 / apogee.constants.meters_per_kilometer

TEAM_COLORS = {
    "blue": [40, 110, 255, 255],
    "red": [255, 55, 55, 255],
}
DEFAULT_ENTITY_COLOR = [200, 200, 200, 255]
XYZ_COLORS = [[255, 75, 75], [75, 220, 100], [75, 140, 255]]
VECTOR_COLORS = {
    "velocity": [60, 230, 100],
    "acceleration": [255, 180, 40],
}
VECTOR_DISPLAY_SCALES = {
    "velocity": 1.0,
    "acceleration": 10.0,
}


def _time_column(axis, values):
    values = np.asarray(values, dtype=np.float64)
    if axis.kind == "sequence":
        return rr.TimeColumn(axis.key, sequence=values.astype(np.int64))
    if axis.kind == "time":
        return rr.TimeColumn(
            axis.key,
            duration=values * TIME_UNIT_TO_SECONDS[axis.unit],
        )
    raise ValueError(f"Axis {axis.key} is not a timeline: {axis.kind}")


def _finite_runs(values):
    valid = np.isfinite(values).all(axis=1)
    boundaries = np.flatnonzero(np.diff(np.r_[False, valid, False]))
    return [slice(start, stop) for start, stop in boundaries.reshape((-1, 2))]


def _positions_on_axis(
    position_axis,
    position_coordinates,
    positions,
    target_axis,
    target_coordinates,
):
    """Align scenario arrow origins when a vector has its own timeline."""

    source = np.array(position_coordinates, dtype=np.float64, copy=True)
    target = np.array(target_coordinates, dtype=np.float64, copy=True)
    if position_axis.kind != target_axis.kind:
        raise ValueError("Scenario vectors must use compatible timeline kinds")
    if position_axis.kind == "time":
        source *= TIME_UNIT_TO_SECONDS[position_axis.unit]
        target *= TIME_UNIT_TO_SECONDS[target_axis.unit]
    if np.array_equal(source, target):
        return positions
    if target.size and (target[0] < source[0] or target[-1] > source[-1]):
        raise ValueError("Scenario vector timeline extends beyond position history")
    origins = np.full((len(target), 3), np.nan)
    for run in _finite_runs(positions):
        selected = (target >= source[run.start]) & (target <= source[run.stop - 1])
        origins[selected] = np.column_stack(
            [np.interp(target[selected], source[run], positions[run, component])
             for component in range(3)]
        )
    return origins


def _log_series_metadata(recording, view, **extra):
    recording.log(
        metadata_child(view.path),
        rr.AnyValues(
            axis_key=view.axis.key,
            axis_name=view.axis.name,
            axis_unit=view.axis.unit,
            value_key=view.item.key,
            value_name=view.name,
            value_unit=view.unit,
            **extra,
        ),
        static=True,
    )


def _entity_color(entity):
    if entity is None:
        return DEFAULT_ENTITY_COLOR
    return TEAM_COLORS.get(entity.team.lower(), DEFAULT_ENTITY_COLOR)


def _log_entity_metadata(recording, entity):
    recording.log(
        metadata_child(world_entity(entity)),
        rr.AnyValues(
            entity_id=entity.id,
            display_name=entity.display_name,
            entity_type=entity.type,
            team=entity.team,
        ),
        static=True,
    )


def _log_scenario(recording, catalog):
    recording.log("/world", rr.ViewCoordinates.RIGHT_HAND_Z_UP, static=True)
    recording.log(
        "/world/earth",
        rr.Ellipsoids3D(
            centers=[[0.0, 0.0, 0.0]],
            radii=[apogee.constants.earth_mean_radius_m * METERS_TO_KILOMETERS],
            colors=[[45, 105, 180, 255]],
            labels=["Earth"],
        ),
        static=True,
    )

    vector_lookup = {
        (view.item.entity_id, view.item.system, view.item.key): view
        for view in catalog.views
        if view.source_type == VECTOR_SOURCE
    }
    for entity in catalog.entity_items:
        _log_entity_metadata(recording, entity)
        color = _entity_color(entity)
        root = world_entity(entity)
        position_view = vector_lookup.get((entity.id, "kinematics", "position"))
        if position_view is None:
            continue

        position = position_view.item
        positions = position_view.values * METERS_TO_KILOMETERS
        if len(positions) == 0:
            continue

        position_axis = position_view.axis
        valid_positions = np.isfinite(positions).all(axis=1)
        recording.log(
            root,
            rr.Points3D.from_fields(
                colors=[color],
                radii=rr.Radius.ui_points(8.0),
                labels=[entity.display_name],
                show_labels=True,
                point_shading="flat",
            ),
            static=True,
        )
        recording.send_columns(
            root,
            indexes=[_time_column(position_axis, position_view.coordinates)],
            # Empty batches clear disappeared entities instead of retaining their last point.
            columns=rr.Points3D.columns(positions=positions[valid_positions]).partition(
                valid_positions.astype(np.int64)
            ),
        )
        recording.log(
            world_trajectory(entity),
            rr.LineStrips3D(
                [positions[run] for run in _finite_runs(positions)],
                colors=[color],
                radii=rr.Radius.ui_points(2.0),
            ),
            static=True,
        )

        for quantity in ("velocity", "acceleration"):
            series_view = vector_lookup.get((entity.id, "kinematics", quantity))
            if series_view is None:
                continue
            series = series_view.item
            vectors = (
                series_view.values
                * METERS_TO_KILOMETERS
                * VECTOR_DISPLAY_SCALES[quantity]
            )
            if series.frame != position.frame:
                raise ValueError(
                    f"Scenario vectors {position.key} and {series.key} use "
                    f"different frames"
                )
            origins = _positions_on_axis(
                position_axis,
                position_view.coordinates,
                positions,
                series_view.axis,
                series_view.coordinates,
            )
            path = world_vector(entity, series)
            valid_vectors = np.isfinite(origins).all(axis=1) & np.isfinite(vectors).all(axis=1)
            recording.log(
                path,
                rr.Arrows3D.from_fields(colors=[VECTOR_COLORS[quantity]]),
                static=True,
            )
            recording.send_columns(
                path,
                indexes=[_time_column(series_view.axis, series_view.coordinates)],
                columns=rr.Arrows3D.columns(
                    origins=origins[valid_vectors], vectors=vectors[valid_vectors]
                ).partition(valid_vectors.astype(np.int64)),
            )


def _log_scalar(recording, view):
    recording.log(
        view.path,
        rr.SeriesLines(names=view.name, colors=[_entity_color(view.entity)]),
        static=True,
    )
    recording.send_columns(
        view.path,
        indexes=[_time_column(view.axis, view.coordinates)],
        columns=rr.Scalars.columns(scalars=view.values),
    )
    _log_series_metadata(recording, view)


def _log_vector(recording, view):
    recording.log(
        view.path,
        rr.SeriesLines(names=["X", "Y", "Z"], colors=XYZ_COLORS),
        static=True,
    )
    recording.send_columns(
        view.path,
        indexes=[_time_column(view.axis, view.coordinates)],
        columns=rr.Scalars.columns(scalars=view.values),
    )
    _log_series_metadata(recording, view, frame=view.item.frame)


def _log_text(recording, view):
    _log_series_metadata(recording, view)
    for coordinate, value in zip(view.coordinates, view.values):
        if view.axis.kind == "sequence":
            recording.set_time(view.axis.key, sequence=int(coordinate))
        else:
            recording.set_time(
                view.axis.key, duration=float(coordinate) * TIME_UNIT_TO_SECONDS[view.axis.unit]
            )
        recording.log(
            view.path, rr.Clear(recursive=False) if value is None else rr.TextLog(value)
        )
    recording.disable_timeline(view.axis.key)


VIEW_LOGGERS = {
    SCALAR_SOURCE: _log_scalar,
    VECTOR_SOURCE: _log_vector,
    TEXT_SOURCE: _log_text,
}


def _log_result(result, recording, blueprint=None):
    """Log only the scene and timeline telemetry from a simulation result."""

    catalog = build_telemetry_catalog(result)
    if blueprint is None:
        blueprint = build_blueprint(catalog)

    _log_scenario(recording, catalog)
    for view in catalog.metadata:
        value_key = {
            SCALAR_SOURCE: "numeric_value", VECTOR_SOURCE: "vector_value", TEXT_SOURCE: "text_value",
        }[view.source_type]
        _log_series_metadata(recording, view, **{value_key: view.values.tolist()})
    for view in catalog.views:
        VIEW_LOGGERS[view.source_type](recording, view)

    recording.send_blueprint(blueprint)
    recording.flush()


def view_rerun(result, *, on_spawn=None):
    """Open an owned viewer and send one completed scene and telemetry result."""

    with socket.socket() as port_socket:
        port_socket.bind(("127.0.0.1", 0))
        port = port_socket.getsockname()[1]

    recording = rr.RecordingStream(APPLICATION_ID)
    viewer = None
    try:
        viewer_path = Path(rr.__file__).resolve().parent.parent / "rerun_cli" / "rerun.exe"
        viewer = ViewerClient.spawn(
            port=port,
            hide_welcome_screen=True,
            detach_process=False,
            executable_path=str(viewer_path) if viewer_path.is_file() else None,
        )
        if on_spawn is not None:
            on_spawn(viewer)
        rr.connect_grpc(viewer.url, recording=recording)
        _log_result(result, recording)
        return viewer
    except Exception:
        if viewer is not None:
            viewer.close()
        raise
    finally:
        recording.disconnect()
