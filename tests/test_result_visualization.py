from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import rerun as rr

import apogee
from scenario import create_params_from_text, default_parameter_values
from visualization import rerun_adapter
from visualization.rerun_adapter import _log_result
from visualization.telemetry_catalog import build_telemetry_catalog


def _parameter_values(params):
    return {
        spec.path: apogee.get_parameter(params, spec.path)
        for spec in apogee.parameter_specs()
    }


def _short_result():
    params = apogee.Params()
    apogee.set_parameter(params, "simulation.duration_s", 0.1)
    return apogee.run_sim(params)


def _telemetry_result(coordinates):
    axis = SimpleNamespace(
        key="timeline", name="Timeline", kind="time", unit="s",
        values=np.array(coordinates, dtype=np.float64),
    )
    scalar = SimpleNamespace(
        entity_id=0, system="test", key="value", name="Value", unit="",
        axis_key=axis.key, values=np.arange(len(coordinates), dtype=np.float64),
    )
    return SimpleNamespace(entities=[], axes=[axis], vectors=[], scalars=[scalar])


def test_parameter_schema_defaults_and_text_round_trip():
    specs = apogee.parameter_specs()
    paths = [spec.path for spec in specs]
    defaults = _parameter_values(apogee.Params())
    displayed = default_parameter_values()
    groups = list(dict.fromkeys(spec.group for spec in specs))
    specs_by_path = {spec.path: spec for spec in specs}

    assert specs
    assert len(paths) == len(set(paths))
    assert set(paths) == set(defaults)
    assert displayed.keys() == defaults.keys()
    assert all(spec.group and spec.name for spec in specs)

    expected_groups = [
        "Simulation",
        "Radar Analysis",
        "Blue Radar",
        "Blue Satellite",
        "Red Missile",
        "Blue Interceptor",
    ]
    assert set(expected_groups) <= set(groups)
    assert [groups.index(group) for group in expected_groups] == sorted(
        groups.index(group) for group in expected_groups
    )

    required_paths = {
        "radar_analysis.max_range_m",
        "radar_analysis.range_samples",
        "blue_radar.ground.latitude_deg",
        "blue_radar.ground.longitude_deg",
        "blue_radar.ground.altitude_m",
        "blue_radar.radar.frequency_hz",
        "blue_radar.radar.pulse_width_us",
        "blue_radar.radar.pri_us",
        "blue_radar.radar.pulse_num",
        "blue_radar.radar.range_window",
        "blue_radar.radar.doppler_window",
        "blue_radar.radar_signature_dbsm",
        "blue_satellite.satellite.orbital_altitude_m",
        "blue_satellite.satellite.orbit_direction",
        "blue_satellite.satellite.inclination_deg",
        "blue_satellite.satellite.ascending_node_deg",
        "blue_satellite.satellite.orbital_phase_deg",
        "blue_satellite.radar_signature_dbsm",
        "red_missile.initial_pursuit.latitude_deg",
        "red_missile.initial_pursuit.longitude_deg",
        "red_missile.initial_pursuit.altitude_m",
        "red_missile.initial_pursuit.speed_mps",
        "red_missile.radar_signature_dbsm",
        "blue_interceptor.initial_pursuit.latitude_deg",
        "blue_interceptor.initial_pursuit.longitude_deg",
        "blue_interceptor.initial_pursuit.altitude_m",
        "blue_interceptor.initial_pursuit.speed_mps",
        "blue_interceptor.radar_signature_dbsm",
    }
    assert required_paths <= set(paths)
    assert specs_by_path["simulation.dt_s"].unit == "s"
    assert specs_by_path["blue_radar.radar.frequency_hz"].name == "Frequency"
    assert defaults["blue_radar.radar.frequency_hz"] == pytest.approx(5e9)
    assert defaults["blue_satellite.satellite.orbital_altitude_m"] == pytest.approx(
        500_000.0
    )
    assert defaults["red_missile.radar_signature_dbsm"] == pytest.approx(-10.0)

    assert not any(
        path.startswith("blue_satellite.initial_kinematics") for path in paths
    )
    assert not any(
        path.startswith("red_missile.initial_kinematics") for path in paths
    )
    assert not any(
        path.startswith("blue_interceptor.initial_kinematics") for path in paths
    )

    edited_values = {
        path: not value if isinstance(value, bool) else "hamming" if isinstance(value, str)
        else value + (1 if isinstance(value, int) else 0.125)
        for path, value in defaults.items()
    }
    edited_text = {path: str(value) for path, value in edited_values.items()}
    edited = _parameter_values(create_params_from_text(edited_text))
    for path, original in defaults.items():
        if isinstance(original, bool):
            assert displayed[path] == str(original)
            assert edited[path] is edited_values[path]
        elif isinstance(original, str):
            assert displayed[path] == original
            assert edited[path] == edited_values[path]
        else:
            assert float(displayed[path]) == pytest.approx(original)
            assert edited[path] == pytest.approx(edited_values[path])


def test_edited_run_contains_complete_kinematic_histories():
    values = default_parameter_values()
    values["simulation.dt_s"] = "0.25"
    values["simulation.duration_s"] = "0.5"
    values["blue_radar.ground.latitude_deg"] = "0"
    values["blue_radar.ground.longitude_deg"] = "0"
    values["blue_radar.ground.altitude_m"] = "629000"

    result = apogee.run_sim(create_params_from_text(values))
    expected_keys = {
        "blue_radar",
        "blue_satellite",
        "red_missile",
        "blue_interceptor",
    }
    assert {entity.key for entity in result.entities} == expected_keys

    axes = {axis.key: axis for axis in result.axes}
    simulation_time = axes["simulation_time"].values
    assert simulation_time == pytest.approx([0.0, 0.25, 0.5])

    radar = next(entity for entity in result.entities if entity.key == "blue_radar")
    radar_position = next(
        series
        for series in result.vectors
        if series.entity_id == radar.id and series.key == "position"
    )
    assert radar_position.values[0].x == pytest.approx(7_000_000.0)

    for entity in result.entities:
        vectors = [
            series
            for series in result.vectors
            if series.entity_id == entity.id and series.system == "kinematics"
        ]
        speed = next(
            series
            for series in result.scalars
            if series.entity_id == entity.id and series.key == "speed"
        )
        assert [series.key for series in vectors] == [
            "position",
            "velocity",
            "acceleration",
        ]
        assert all(series.frame == "eci" for series in vectors)
        assert all(len(series.values) == len(simulation_time) for series in vectors)
        assert len(speed.values) == len(simulation_time)


def test_ground_lla_and_earth_rotation_define_radar_kinematics():
    params = apogee.Params()
    apogee.set_parameter(params, "simulation.dt_s", 1.0)
    apogee.set_parameter(params, "simulation.duration_s", 2.0)
    apogee.set_parameter(params, "blue_radar.ground.latitude_deg", 0.0)
    apogee.set_parameter(params, "blue_radar.ground.longitude_deg", 0.0)
    apogee.set_parameter(params, "blue_radar.ground.altitude_m", 0.0)

    result = apogee.run_sim(params)
    radar = next(entity for entity in result.entities if entity.key == "blue_radar")
    position = next(
        item for item in result.vectors
        if item.entity_id == radar.id and item.key == "position"
    )
    velocity = next(
        item for item in result.vectors
        if item.entity_id == radar.id and item.key == "velocity"
    )

    assert position.values[0].x == pytest.approx(apogee.constants.earth_mean_radius_m)
    assert position.values[0].y == pytest.approx(0.0, abs=1e-9)
    assert position.values[1].y > 0.0
    assert velocity.values[0].y == pytest.approx(
        apogee.constants.earth_rotation_rate_rad_s
        * apogee.constants.earth_mean_radius_m
    )


def test_initial_pursuit_velocities_point_at_initial_targets():
    params = apogee.Params()
    apogee.set_parameter(params, "simulation.duration_s", 0.1)
    result = apogee.run_sim(params)
    entities = {entity.key: entity for entity in result.entities}

    def initial_vector(entity_key, vector_key):
        entity = entities[entity_key]
        value = next(
            item for item in result.vectors
            if item.entity_id == entity.id and item.key == vector_key
        ).values[0]
        return np.array([value.x, value.y, value.z])

    for entity_key, target_key in (
        ("red_missile", "blue_satellite"),
        ("blue_interceptor", "red_missile"),
    ):
        position = initial_vector(entity_key, "position")
        target_position = initial_vector(target_key, "position")
        velocity = initial_vector(entity_key, "velocity")
        acceleration = initial_vector(entity_key, "acceleration")
        target_direction = target_position - position

        assert np.linalg.norm(np.cross(velocity, target_direction)) == pytest.approx(
            0.0, abs=1e-3
        )
        assert np.dot(velocity, target_direction) > 0.0
        assert acceleration == pytest.approx(np.zeros(3))


def test_satellite_altitude_and_direction_define_circular_state():
    params = apogee.Params()
    altitude_m = 1_000_000.0
    apogee.set_parameter(params, "simulation.duration_s", 0.1)
    apogee.set_parameter(
        params, "blue_satellite.satellite.orbital_altitude_m", altitude_m
    )
    apogee.set_parameter(
        params, "blue_satellite.satellite.orbit_direction", -1.0
    )

    result = apogee.run_sim(params)
    satellite = next(
        entity for entity in result.entities if entity.key == "blue_satellite"
    )
    position = next(
        item for item in result.vectors
        if item.entity_id == satellite.id and item.key == "position"
    ).values[0]
    velocity = next(
        item for item in result.vectors
        if item.entity_id == satellite.id and item.key == "velocity"
    ).values[0]
    radius_m = apogee.constants.earth_mean_radius_m + altitude_m

    assert position.y == pytest.approx(radius_m)
    assert velocity.x == pytest.approx(
        (apogee.constants.earth_mu_m3_s2 / radius_m) ** 0.5
    )


def test_satellite_angles_orient_the_circular_orbit():
    params = apogee.Params()
    altitude_m = 500_000.0
    apogee.set_parameter(params, "simulation.duration_s", 0.1)
    apogee.set_parameter(
        params, "blue_satellite.satellite.inclination_deg", 63.0
    )
    apogee.set_parameter(
        params, "blue_satellite.satellite.ascending_node_deg", 25.0
    )
    apogee.set_parameter(
        params, "blue_satellite.satellite.orbital_phase_deg", 40.0
    )

    result = apogee.run_sim(params)
    satellite = next(
        entity for entity in result.entities if entity.key == "blue_satellite"
    )
    position_value = next(
        item for item in result.vectors
        if item.entity_id == satellite.id and item.key == "position"
    ).values[0]
    velocity_value = next(
        item for item in result.vectors
        if item.entity_id == satellite.id and item.key == "velocity"
    ).values[0]
    position = np.array([position_value.x, position_value.y, position_value.z])
    velocity = np.array([velocity_value.x, velocity_value.y, velocity_value.z])
    radius_m = apogee.constants.earth_mean_radius_m + altitude_m

    assert np.linalg.norm(position) == pytest.approx(radius_m)
    assert np.linalg.norm(velocity) == pytest.approx(
        (apogee.constants.earth_mu_m3_s2 / radius_m) ** 0.5
    )
    assert np.dot(position, velocity) == pytest.approx(0.0, abs=1e-5)
    assert position[2] != pytest.approx(0.0)


def test_runtime_radar_parameters_are_finalized_and_logged():
    params = apogee.Params()
    apogee.set_parameter(params, "simulation.duration_s", 0.1)
    apogee.set_parameter(params, "blue_radar.radar.bandwidth_hz", 10_000.0)
    apogee.set_parameter(params, "blue_radar.radar.pulse_width_us", 100.0)
    apogee.set_parameter(params, "blue_radar.radar.pri_us", 1_000.0)

    baseline = apogee.run_sim(params)
    radar = next(entity for entity in baseline.entities if entity.key == "blue_radar")

    def logged_parameter(result, key):
        return next(item.values[0] for item in result.scalars
                    if item.entity_id == radar.id and item.system == "radars"
                    and item.key == f"index:0/params/{key}")

    assert logged_parameter(baseline, "sampling_rate_hz") == pytest.approx(30_000.0)
    assert logged_parameter(baseline, "pw_s") == pytest.approx(100e-6)
    assert logged_parameter(baseline, "pri_s") == pytest.approx(1_000e-6)
    assert logged_parameter(baseline, "wavelength_m") == pytest.approx(
        apogee.constants.speed_of_light_mps / 5e9
    )

    power_path = "blue_radar.radar.power_dbw"
    apogee.set_parameter(
        params,
        power_path,
        apogee.get_parameter(params, power_path) + 10.0,
    )
    rcs_path = "red_missile.radar_signature_dbsm"
    apogee.set_parameter(
        params,
        rcs_path,
        apogee.get_parameter(params, rcs_path) + 10.0,
    )
    frequency_path = "blue_radar.radar.frequency_hz"
    apogee.set_parameter(
        params,
        frequency_path,
        apogee.get_parameter(params, frequency_path) * 2.0,
    )
    edited = apogee.run_sim(params)
    assert logged_parameter(edited, "power_w") == pytest.approx(
        10.0 * logged_parameter(baseline, "power_w")
    )
    assert logged_parameter(edited, "wavelength_m") == pytest.approx(
        0.5 * logged_parameter(baseline, "wavelength_m")
    )
    target = next(entity for entity in edited.entities if entity.key == "red_missile")
    assert next(item.values[0] for item in edited.scalars
                if item.entity_id == target.id and item.key == "radar_signature_dbsm") == pytest.approx(
        apogee.get_parameter(params, rcs_path)
    )


def test_logged_radar_maps_and_state_share_the_simulation_timeline():
    params = apogee.Params()
    apogee.set_parameter(params, "simulation.duration_s", 0.3)
    apogee.set_parameter(params, "blue_radar.radar.bandwidth_hz", 10_000.0)
    apogee.set_parameter(params, "blue_radar.radar.pulse_width_us", 100.0)
    apogee.set_parameter(params, "blue_radar.radar.pri_us", 1_000.0)
    # Place the target 100 km above the radar, inside its 15–150 km detection window.
    apogee.set_parameter(params, "red_missile.initial_pursuit.latitude_deg", 0.0)
    apogee.set_parameter(params, "red_missile.initial_pursuit.longitude_deg", 180.0)
    apogee.set_parameter(params, "red_missile.initial_pursuit.altitude_m", 100_000.0)

    result = apogee.run_sim(params)
    radar = next(entity for entity in result.entities if entity.key == "blue_radar")
    timeline = next(axis for axis in result.axes if axis.key == "simulation_time")
    assert timeline.values == pytest.approx([0.0, 0.1, 0.2])
    arrays = {item.key: item for item in result.arrays if item.entity_id == radar.id}
    for key in ("range_pulse_map", "range_doppler_map"):
        series = arrays[f"index:0/state/{key}"]
        assert series.system == "radars"
        assert series.axis_key == timeline.key
        assert len(series.values) == len(timeline.values)
        columns = 16 if key == "range_pulse_map" else 64
        assert all((sample.rows, sample.columns) == (27, columns) for sample in series.values)
        assert all(len(sample.values) == 27 * columns for sample in series.values)
        assert all(np.isfinite(sample.values).all() for sample in series.values)
    waveform = arrays["index:0/state/wf"]
    assert all((sample.rows, sample.columns) == (3, 1) for sample in waveform.values)

    scalar_fields = {item.key: item for item in result.scalars
                     if item.entity_id == radar.id and item.system == "radars"}
    for key in ("target_range_m", "target_vel_mps", "signal_to_noise_db"):
        series = scalar_fields[f"index:0/state/{key}"]
        assert series.axis_key == timeline.key
        assert len(series.values) == len(timeline.values)
        assert np.isfinite(series.values).all()
    assert scalar_fields["index:0/params/pulse_width_us"].is_static
    assert scalar_fields["index:0/params/pulse_width_us"].values == pytest.approx([100.0])
    assert scalar_fields["index:0/params/pri_us"].is_static
    assert scalar_fields["index:0/params/pri_us"].values == pytest.approx([1_000.0])
    assert not result.grid_series


def test_telemetry_catalog_contains_only_timeline_series():
    catalog = build_telemetry_catalog(_short_result())

    assert catalog.views
    assert all(view.axis.kind in {"time", "sequence"} for view in catalog.views)
    assert all(view.path.startswith("/telemetry/") for view in catalog.views)
    assert all(not view.coordinates.flags.writeable for view in catalog.views)
    assert all(not view.values.flags.writeable for view in catalog.views)
    assert {view.item.key for view in catalog.views} >= {
        "position",
        "velocity",
        "acceleration",
        "speed",
    }


def test_telemetry_catalog_rejects_duplicate_axis_keys():
    result = _telemetry_result([0.0, 1.0])
    result.axes.append(result.axes[0])
    with pytest.raises(ValueError, match="Axis keys must be unique"):
        build_telemetry_catalog(result)


def test_telemetry_catalog_rejects_multidimensional_timelines():
    with pytest.raises(ValueError, match="one-dimensional"):
        build_telemetry_catalog(_telemetry_result([[0.0, 1.0]]))


def test_telemetry_catalog_rejects_multidimensional_scalar_values():
    result = _telemetry_result([0.0])
    result.scalars[0].values = np.array([[1.0, 2.0]])
    with pytest.raises(ValueError, match="must be scalar"):
        build_telemetry_catalog(result)


def test_telemetry_catalog_owns_its_read_only_arrays():
    result = _telemetry_result([0.0, 1.0])
    view = build_telemetry_catalog(result).views[0]
    result.axes[0].values[0] = 2.0
    result.scalars[0].values[0] = 3.0
    assert view.coordinates.tolist() == [0.0, 1.0]
    assert view.values.tolist() == [0.0, 1.0]
    assert not view.coordinates.flags.writeable
    assert not view.values.flags.writeable


def test_rerun_logging_emits_scene_and_telemetry_but_no_analysis_artifacts():
    class NoAnalysisAccess:
        def __init__(self, result):
            self._result = result

        def __getattr__(self, name):
            if name in {"curves", "grid_series", "metric_tables"}:
                raise AssertionError(f"Rerun accessed analysis collection {name}")
            return getattr(self._result, name)

    class RecordingSpy:
        def __init__(self):
            self.logs = []
            self.column_paths = []
            self.blueprint = None

        def log(self, path, *archetypes, **kwargs):
            self.logs.append((path, archetypes, kwargs))

        def send_columns(self, path, **kwargs):
            self.column_paths.append(path)

        def send_blueprint(self, blueprint):
            self.blueprint = blueprint

        def flush(self):
            pass

    recording = RecordingSpy()
    _log_result(NoAnalysisAccess(_short_result()), recording)

    paths = [path for path, unused, unused_kwargs in recording.logs]
    paths.extend(recording.column_paths)
    assert any(path.startswith("/world") for path in paths)
    assert any(path.startswith("/telemetry") for path in paths)
    assert not any(path.startswith("/analysis") for path in paths)

    archetype_names = {
        type(archetype).__name__
        for unused_path, archetypes, unused_kwargs in recording.logs
        for archetype in archetypes
    }
    assert archetype_names.isdisjoint(
        {"Image", "EncodedImage", "Tensor", "TextDocument"}
    )
    assert recording.blueprint is not None


def test_real_result_logs_scene_and_telemetry_to_memory():
    recording = rr.RecordingStream("apogee-tests")
    memory = recording.memory_recording()
    try:
        _log_result(_short_result(), recording)
        assert memory.num_msgs() > 0
        assert len(memory.drain_as_bytes()) > 0
    finally:
        recording.disconnect()


def test_view_rerun_uses_an_available_port_and_no_recording_file(monkeypatch):
    port_socket = Mock()
    port_socket.__enter__ = Mock(return_value=port_socket)
    port_socket.__exit__ = Mock(return_value=None)
    port_socket.getsockname.return_value = ("127.0.0.1", 43210)
    recording = Mock()
    viewer = Mock(url="rerun+http://127.0.0.1:43210/proxy")
    spawn = Mock(return_value=viewer)
    connect = Mock()
    log_result = Mock()
    monkeypatch.setattr(
        rerun_adapter.socket,
        "socket",
        Mock(return_value=port_socket),
    )
    monkeypatch.setattr(
        rerun_adapter.rr,
        "RecordingStream",
        Mock(return_value=recording),
    )
    monkeypatch.setattr(rerun_adapter.ViewerClient, "spawn", spawn)
    monkeypatch.setattr(rerun_adapter.rr, "connect_grpc", connect)
    monkeypatch.setattr(rerun_adapter, "_log_result", log_result)

    result = object()
    on_spawn = Mock()
    viewer = rerun_adapter.view_rerun(result, on_spawn=on_spawn)

    port_socket.bind.assert_called_once_with(("127.0.0.1", 0))
    assert spawn.call_args.kwargs["port"] == 43210
    assert spawn.call_args.kwargs["detach_process"] is False
    connect.assert_called_once_with("rerun+http://127.0.0.1:43210/proxy", recording=recording)
    on_spawn.assert_called_once_with(viewer)
    log_result.assert_called_once_with(result, recording)
    recording.save.assert_not_called()
    recording.disconnect.assert_called_once()
