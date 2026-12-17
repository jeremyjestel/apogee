# Adding analysis visualizations

Calculations publish semantic data to C++ `Result`. They never construct Qt,
Matplotlib, or Rerun objects.

## Recording entity and component state

`Logger::log(entities, time_s)` records the fields described by each type's
`data_fields()` tuple. Descriptions live beside the data definitions, following
the existing parameter-metadata pattern. C++20 cannot discover struct members
automatically: describe a new member there once; supported shapes require no
logger, binding, or renderer changes.

The logger traverses nested data, optional components, and component lists.
It records all described fields, including runtime radar parameters and derived
values. It reads state without running models or changing their calculations.

| Field shape | Result collection | Python presentation |
| --- | --- | --- |
| Number, boolean, enum | `scalars` | Analysis curve and Rerun time series |
| 3D vector | `vectors` | XYZ analysis curves and Rerun time series |
| Text | `texts` | Analysis table and Rerun text log |
| Matrix or numeric list | `arrays` | Raw array inspector with time controls |

Timeline histories share `simulation_time`. Booleans and enums retain their numeric
values. Missing numeric/vector samples are NaN; missing text/array samples are
`None`. An empty string or array remains a present sample. Arrays retain their
own dimensions and row-major complex values at every timestep, so empty and
resized matrices are valid. The inspector offers real, imaginary, and magnitude
views without modifying the saved data or assuming radar axes.

Configuration series use `is_static = true` and one owned sample while they remain
unchanged and present throughout the run. This includes entity identity/physical
settings, component names, and fields under a `params` path segment. If a value
changes or disappears, the logger restores its complete timeline, including the
preceding constant values and any missing samples. Fields first appearing after
the first timestep keep missing padding and a full timeline. Flat runtime state
still keeps its history for playback.

Static numbers/text appear in entity descriptions and Rerun metadata instead of
timeline plots. Static arrays have one configuration frame. Time-indexed maps
keep every frame because their inspectors expose time controls. Native array
frames convert directly to NumPy only when selected, with one converted frame
cached per series. Completed native results must not be mutated while their
catalog is in use; Python-owned inputs are copied when the catalog is built.

Entity IDs identify histories independently of list order. Named components use
their unique, stable names within the owning collection; unnamed components use
their list positions. Renaming a component starts a new history. Target lists
record entity IDs instead of recursively duplicating the targets' state.
Components/entities appearing later receive missing samples for earlier times;
their histories also retain gaps when they disappear.

The logger emits `(entity_id, system, key)` identities. A radar field might use
`(1, "radars", "name:tracking/state/target_range_m")`; component names are escaped
to avoid path collisions. Python analysis adds a `history/` prefix to generated
product keys. Rerun's 3D scene continues to use the explicit ECI kinematics roles
`position`, `velocity`, and `acceleration`; other vectors become telemetry.

Keep `logger.log` before motion advances, as in the main simulation loop, so the
recorded state and subsystem outputs share the same timestamp. Sample times
must be finite and strictly increasing.

## Choose one of three shapes

| Result type | Use it for | Presentation |
| --- | --- | --- |
| `Curve1D` | Static Y-versus-X results | Matplotlib line plot |
| `GridSeries2D` | One or more time-indexed 2D scalar fields | Heatmap with time controls |
| `MetricTable` | Related scalar metrics, constant or time-indexed | Qt table with time controls |

Timeline scene data uses `ScalarSeries` or `VectorSeries3` instead and is sent
to Rerun automatically.

## Adding a calculation

1. Perform the calculation in C++.
2. Append its result to `result.curves`, `result.grid_series`, or
   `result.metric_tables`.
3. Rebuild and run.

Python's analysis catalog normalizes all products in those collections. The
renderer registry selects the existing view from the product shape. No path,
tab, serialization, or Rerun changes are required.

Every product supplies:

- `entity_id`: owner, or `0` for global analysis
- `system`: subsystem grouping
- `key`: stable machine identity
- `name`: user-facing title
- `presentation.group`: optional navigator subgroup
- `presentation.order`: optional display order

The tuple `(entity_id, system, key)` must be unique.

## Shape contracts

### Curve1D

```text
values.size() == x_axis.values.size()
```

Use it for a completed parameter sweep such as SNR versus range. Do not add a
synthetic time axis to a static curve.

### GridSeries2D

Values contain consecutive row-major frames:

```text
values.size() == time_axis.values.size() * rows * columns
x_axis.values.size() == columns
y_axis.values.size() == rows
```

A static grid is one frame. Always use one series rather than one product per
timestep; the navigator remains compact and the renderer updates one mesh.

### MetricTable

Each `MetricSeries.values` contains either:

- one constant value for the complete run, or
- one value per `MetricTable.time_axis` sample.

This allows a single state table to combine time-varying target range/SNR with
constant parameters such as PW and PRI.

## Adding a genuinely new shape

Only introduce another result type when these three cannot represent the data
faithfully. The extension points are deliberately small:

1. Define and bind the C++ DTO.
2. Add one normalizer in `src/python/analysis/catalog.py`.
3. Add one widget factory to `RENDERERS` in `src/python/analysis/renderers.py`.

The navigator and unified application shell require no changes. Rerun requires
changes only for genuine scene or timeline telemetry.
