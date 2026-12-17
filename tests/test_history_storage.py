"""Configuration storage and on-demand array conversion, without model execution."""

import gc
import warnings
from types import SimpleNamespace as Data

import numpy as np
import pytest

import apogee
from analysis.catalog import ARRAY_SERIES, ArrayFrames, build_analysis_catalog
from visualization.telemetry_catalog import build_telemetry_catalog
from visualization.rerun_adapter import _log_result
import rerun as rr


def _result():
    return Data(
        entities=[Data(id=1, key="item", display_name="Item", type="test", team="blue")],
        axes=[Data(key="time", name="Time", unit="s", kind="time", values=[0, 1, 2])],
        scalars=[], vectors=[], texts=[], arrays=[], curves=[], grid_series=[], metric_tables=[],
    )


def _series(key, values, **kwargs):
    return Data(entity_id=1, system="custom", key=key, name=key, unit="",
                axis_key="time", values=values, is_static=True, **kwargs)


def test_static_configuration_is_described_once_and_omitted_from_timeline_plots():
    result = _result()
    result.scalars = [_series("setting", [42])]
    result.texts = [_series("label", ["Example"])]
    state = _series("state", [1, 1, 1])
    state.is_static = False
    result.scalars.append(state)

    catalog = build_analysis_catalog(result)
    description = next(product for product in catalog.products if product.key == "description")
    metadata = {metric.key: metric.values.tolist() for metric in description.metrics}
    assert metadata["setting"] == [42]
    assert metadata["label"] == ["Example"]
    assert [product.key for product in catalog.products] == ["description", "history/state"]
    assert catalog.products[1].values.tolist() == [1, 1, 1]

    telemetry = build_telemetry_catalog(result)
    assert [view.item.key for view in telemetry.views] == ["state"]
    assert {view.item.key for view in telemetry.metadata} == {"setting", "label"}


@pytest.mark.parametrize("values", [[], [1, 2, 3]])
def test_static_series_requires_exactly_one_sample(values):
    result = _result()
    result.scalars = [_series("setting", values)]
    with pytest.raises(ValueError, match="does not match"):
        build_analysis_catalog(result)
    with pytest.raises(ValueError, match="does not match"):
        build_telemetry_catalog(result)


def test_native_frame_conversion_is_lazy_and_retains_only_one_converted_frame():
    calls = []

    class Frame:
        rows = columns = 2

        def __init__(self, value):
            self.value = value

        def to_numpy(self):
            calls.append(self.value)
            values = np.full((2, 2), self.value, dtype=complex)
            values.setflags(write=False)
            return values

    result = _result()
    series = _series("frames", [Frame(1), Frame(2), Frame(3)])
    series.is_static = False
    result.arrays = [series]
    product = next(product for product in build_analysis_catalog(result).products if product.kind == ARRAY_SERIES)
    assert calls == []
    assert len(product.samples) == 3
    first = product.samples[0]
    assert product.samples[0] is first
    np.testing.assert_array_equal(product.samples[2], np.full((2, 2), 3))
    assert calls == [1, 3]
    assert product.samples[0] is not first
    assert calls == [1, 3, 1]
    assert not product.samples[-1].flags.writeable


def test_native_numpy_frame_owns_its_data_and_survives_result_release():
    sample = apogee.ArraySample()
    sample.rows, sample.columns = 1, 2
    sample.values = [1 + 2j, 3 - 4j]
    series = apogee.ArraySeries()
    series.values = [sample]
    result = apogee.Result()
    result.arrays = [series]
    frames = ArrayFrames(tuple(result.arrays[0].values))
    del sample, series, result
    gc.collect()
    converted = frames[0]
    assert converted.tolist() == [[1 + 2j, 3 - 4j]]
    assert converted.flags.owndata and not converted.flags.writeable


def test_static_array_has_one_configuration_frame():
    result = _result()
    result.arrays = [_series("matrix", [Data(rows=1, columns=2, values=[1j, 2])])]
    product = next(product for product in build_analysis_catalog(result).products if product.kind == ARRAY_SERIES)
    assert product.is_static
    assert product.axes[0].kind == "static"
    assert len(product.samples) == 1
    assert product.samples[0].tolist() == [[1j, 2]]


def test_native_frame_rejects_inconsistent_dimensions():
    sample = apogee.ArraySample()
    sample.rows, sample.columns, sample.values = 2, 2, [1]
    with pytest.raises(ValueError, match="dimensions do not match"):
        sample.to_numpy()


def test_static_metadata_exports_mixed_types_without_arrow_schema_conflicts():
    result = _result()
    result.scalars = [_series("setting", [42])]
    result.texts = [_series("label", ["Example"])]
    recording = rr.RecordingStream("configuration-metadata-tests")
    memory = recording.memory_recording()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            _log_result(result, recording)
        assert memory.num_msgs() > 0
    finally:
        recording.disconnect()


def test_configuration_array_inspector_hides_time_controls(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from analysis.renderers import ArraySeriesWidget

    application = QApplication.instance() or QApplication([])
    result = _result()
    result.arrays = [_series("matrix", [Data(rows=1, columns=2, values=[1j, 2])])]
    product = next(product for product in build_analysis_catalog(result).products if product.kind == ARRAY_SERIES)
    widget = ArraySeriesWidget(product)
    assert widget.time_control.isHidden()
    assert "Configuration" in widget.plot.get_title()
    widget.component.setCurrentText("Imaginary")
    np.testing.assert_array_equal(widget.plot.images[0].get_array(), [[1, 0]])
    widget.close()
    application.processEvents()
