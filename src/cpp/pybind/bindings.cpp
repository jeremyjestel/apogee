#include <pybind11/pybind11.h>
#include <pybind11/complex.h>
#include <pybind11/numpy.h>
#include <pybind11/stl.h>

#include <algorithm>
#include <stdexcept>
#include <string>
#include <tuple>
#include <type_traits>
#include <vector>

#include "math/constants.hpp"
#include "core/entity_definition.hpp"
#include "motion/kinematic_state.hpp"
#include "core/result.hpp"
#include "scenarios/scenario_params.hpp"
#include "params.hpp"
#include "run_sim.hpp"
#include "scenarios/default_scenario.hpp"

namespace apogee
{
	namespace py = pybind11;

	namespace
	{
		template <typename Value> constexpr const char *parameter_value_type()
		{
			if constexpr (std::is_same_v<Value, std::string>) return "string";
			else if constexpr (std::is_same_v<Value, bool>) return "bool";
			else if constexpr (std::is_integral_v<Value>) return "int";
			else return "float";
		}

		// Expand a parameter struct's descriptor tuple into writable Python fields.
		template <typename Type> void bind_parameter_fields(py::class_<Type> &binding)
		{
			std::apply([&](const auto &...field)
				{ (binding.def_readwrite(field.key, field.member), ...); },
				Type::fields());
		}

		// Register one reusable parameter type with its default constructor and fields.
		template <typename Type> void bind_parameter_class(py::module_ &module, const char *name)
		{
			py::class_<Type> binding{ module, name };
			binding.def(py::init<>());
			bind_parameter_fields(binding);
			if constexpr (std::is_same_v<Type, InitialPursuitParams>)
				binding.def_readwrite("target_key", &InitialPursuitParams::target_key);
		}

		// Visit every described scalar while carrying its UI group and dotted path.
		template <typename Type, typename Visitor>
		void visit_parameter_fields(
			Type &values, const std::string &group, const std::string &prefix, Visitor &visitor)
		{
			std::apply(
				[&](const auto &...field)
				{
					(visitor(
						 ParameterSpec{ group, prefix + "." + field.key, field.name, field.unit,
							parameter_value_type<std::remove_reference_t<decltype(values.*(field.member))>>(),
							{ field.choices.begin(), field.choices.end() } },
						 values.*(field.member)),
						...);
				},
				Type::fields());
		}

		// Flatten the three Vec3 members into the nine editable kinematic values.
		template <typename Visitor>
		void visit_kinematics(KinematicStateECI &state,
			const std::string &group,
			const std::string &prefix,
			Visitor &visitor)
		{
			for (const KinematicParameterField &field : KINEMATIC_PARAMETER_FIELDS)
			{
				double &value = (state.*(field.vector_member))(field.component_index);

				visitor(ParameterSpec{ group, prefix + "." + field.path, field.name, field.unit },
					value);
			}
		}

		// Walk the complete scenario in the same order shown by the parameter window.
		template <typename Visitor> void visit_parameters(ScenarioParams &params, Visitor &&visitor)
		{
			auto &callback = visitor;

			visit_parameter_fields(params.simulation, "Simulation", "simulation", callback);
			visit_parameter_fields(
				params.radar_analysis, "Radar Analysis", "radar_analysis", callback);

			for (EntityDefinition &entity : params.entities)
			{
				if (entity.ground)
				{
					visit_parameter_fields(
						*entity.ground, entity.display_name, entity.key + ".ground", callback);
				}
				else if (entity.satellite)
				{
					visit_parameter_fields(*entity.satellite,
						entity.display_name,
						entity.key + ".satellite",
						callback);
				}
				else if (entity.initial_pursuit)
				{
					visit_parameter_fields(*entity.initial_pursuit,
						entity.display_name,
						entity.key + ".initial_pursuit",
						callback);
				}
				else
				{
					visit_kinematics(entity.initial_kinematics,
						entity.display_name,
						entity.key + ".initial_kinematics",
						callback);
				}

				// Only expose radar fields for definitions that actually own a radar.
				if (entity.radar)
				{
					visit_parameter_fields(
						*entity.radar, entity.display_name, entity.key + ".radar", callback);
				}

				visit_parameter_fields(entity, entity.display_name, entity.key, callback);
			}
		}

		// Build UI metadata from a fresh default scenario so defaults stay in C++.
		std::vector<ParameterSpec> make_parameter_specs(ScenarioParams params)
		{
			std::vector<ParameterSpec> specs;

			visit_parameters(
				params, [&](const ParameterSpec &spec, auto &) { specs.push_back(spec); });

			return specs;
		}

		// Resolve a path once while preserving the stored parameter's native type.
		template <typename Visitor>
		void with_parameter(ScenarioParams &params, const std::string &path, Visitor &&visitor)
		{
			bool found = false;

			visit_parameters(params,
				[&](const ParameterSpec &spec, auto &parameter_value)
				{
					if (spec.path == path)
					{
						visitor(parameter_value);
						found = true;
					}
				});

			if (!found)
			{
				throw std::invalid_argument("Unknown parameter path: " + path);
			}
		}

		py::object get_parameter(ScenarioParams &params, const std::string &path)
		{
			py::object result;
			with_parameter(params, path, [&](const auto &value) { result = py::cast(value); });
			return result;
		}

		void set_parameter(ScenarioParams &params, const std::string &path, const py::object &value)
		{
			with_parameter(params, path, [&](auto &stored)
			{
				using Value = std::remove_reference_t<decltype(stored)>;
				stored = py::cast<Value>(value);
			});
		}

		// Return the actual vector element so Python edits the stored definition.
		EntityDefinition &find_entity_definition(ScenarioParams &params, const std::string &key)
		{
			const auto match = std::find_if(params.entities.begin(),
				params.entities.end(),
				[&](const EntityDefinition &entity) { return entity.key == key; });

			if (match == params.entities.end())
			{
				throw std::invalid_argument("Unknown entity key: " + key);
			}

			return *match;
		}

		EntityDefinition make_entity_definition(const std::string &type,
			const std::string &key, int id)
		{
			const auto defaults = make_default_scenario();
			const auto source = std::find_if(defaults.entities.begin(), defaults.entities.end(),
				[&](const EntityDefinition &entity) { return entity.type == type; });
			if (source == defaults.entities.end())
				throw std::invalid_argument("Unknown entity type: " + type);
			EntityDefinition entity = *source;
			entity.id = id;
			entity.key = key;
			entity.display_name = type + " " + std::to_string(id);
			return entity;
		}
	}

	void bind_module(py::module_ &m)
	{
		m.doc() = "Python bindings for the Apogee simulation";

		// Mirror the shared C++ constants for Python visualization and inspection.
		py::module_ constants_module = m.def_submodule("constants");
		constants_module.attr("speed_of_light_mps") = constants::speed_of_light_mps;
		constants_module.attr("boltzmann_constant_j_per_k") = constants::boltzmann_constant_j_per_k;
		constants_module.attr("reference_noise_temperature_k") =
			constants::reference_noise_temperature_k;
		constants_module.attr("earth_radius_m") = constants::earth_radius_m;
		constants_module.attr("earth_mean_radius_m") = constants::earth_radius_m;
		constants_module.attr("earth_mu_m3_s2") = constants::earth_mu_m3_s2;
		constants_module.attr("earth_rotation_rate_rad_s") = constants::earth_rotation_rate_rad_s;
		constants_module.attr("meters_per_kilometer") = constants::meters_per_kilometer;
		constants_module.attr("eci_frame") = constants::eci_frame;

		// Expose the reusable vector and kinematic state value types first.
		py::class_<Vec3>(m, "Vec3")
			.def(py::init([]() -> Vec3 { return Vec3::Zero(); }))
			.def_property("x",
				[](const Vec3 &value) { return value.x(); },
				[](Vec3 &value, double component) { value.x() = component; })
			.def_property("y",
				[](const Vec3 &value) { return value.y(); },
				[](Vec3 &value, double component) { value.y() = component; })
			.def_property("z",
				[](const Vec3 &value) { return value.z(); },
				[](Vec3 &value, double component) { value.z() = component; });

		py::class_<KinematicStateECI>(m, "KinematicStateECI")
			.def(py::init<>())
			.def_readwrite("pos_m", &KinematicStateECI::pos_m)
			.def_readwrite("vel_mps", &KinematicStateECI::vel_mps)
			.def_readwrite("accel_mps2", &KinematicStateECI::accel_mps2);
		m.attr("KinematicState") = m.attr("KinematicStateECI");

		// Bind generic parameter types without creating entity-specific classes.
		bind_parameter_class<SimulationParams>(m, "SimulationParams");
		bind_parameter_class<RadarParams>(m, "RadarParams");
		bind_parameter_class<GroundParams>(m, "GroundParams");
		bind_parameter_class<SatelliteParams>(m, "SatelliteParams");
		bind_parameter_class<InitialPursuitParams>(m, "InitialPursuitParams");
		bind_parameter_class<RadarAnalysisParams>(m, "RadarAnalysisParams");

		// Keep entity identity read-only while allowing its configurable data to change.
		py::class_<EntityDefinition>(m, "EntityDefinition")
			.def_readonly("id", &EntityDefinition::id)
			.def_readonly("key", &EntityDefinition::key)
			.def_readwrite("display_name", &EntityDefinition::display_name)
			.def_readwrite("type", &EntityDefinition::type)
			.def_readwrite("team", &EntityDefinition::team)
			.def_readwrite("active", &EntityDefinition::active)
			.def_readwrite("initial_kinematics", &EntityDefinition::initial_kinematics)
			.def_property_readonly(
				"ground",
				[](EntityDefinition &entity) -> GroundParams *
				{ return entity.ground ? &*entity.ground : nullptr; },
				py::return_value_policy::reference_internal)
			.def_property_readonly(
				"satellite",
				[](EntityDefinition &entity) -> SatelliteParams *
				{ return entity.satellite ? &*entity.satellite : nullptr; },
				py::return_value_policy::reference_internal)
			.def_property_readonly(
				"initial_pursuit",
				[](EntityDefinition &entity) -> InitialPursuitParams *
				{ return entity.initial_pursuit ? &*entity.initial_pursuit : nullptr; },
				py::return_value_policy::reference_internal)
			// Return the contained optional by reference instead of a Python copy.
			.def_property_readonly(
				"radar",
				[](EntityDefinition &entity) -> RadarParams *
				{ return entity.radar ? &*entity.radar : nullptr; },
				py::return_value_policy::reference_internal)
			.def_readwrite("radar_signature_dbsm", &EntityDefinition::radar_signature_dbsm)
			.def_readwrite("blast_radius", &EntityDefinition::blast_radius)
			.def_readwrite("size_radius", &EntityDefinition::size_radius);

		// Construct Python Params from the four-entity default scenario each run.
		py::class_<ScenarioParams>(m, "Params")
			.def(py::init([]() { return make_default_scenario(); }))
			.def(py::init<const ScenarioParams &>())
			.def_readwrite("entities", &ScenarioParams::entities)
			.def_readwrite("simulation", &ScenarioParams::simulation)
			.def_readwrite("radar_analysis", &ScenarioParams::radar_analysis)
			.def("entity",
				&find_entity_definition,
				py::return_value_policy::reference_internal,
				py::arg("key"));

		// ParameterSpec supplies labels and units without duplicating them in Python.
		py::class_<ParameterSpec>(m, "ParameterSpec")
			.def_readonly("group", &ParameterSpec::group)
			.def_readonly("path", &ParameterSpec::path)
			.def_readonly("name", &ParameterSpec::name)
			.def_readonly("unit", &ParameterSpec::unit)
			.def_readonly("value_type", &ParameterSpec::value_type)
			.def_readonly("choices", &ParameterSpec::choices);

		m.def("parameter_specs",
			[](py::object params) { return make_parameter_specs(params.is_none()
				? make_default_scenario() : params.cast<ScenarioParams>()); },
			py::arg("params") = py::none(),
			"Return the parameter names, units, groups, and attribute paths.");
		m.def("make_entity_definition", &make_entity_definition,
			py::arg("type"), py::arg("key"), py::arg("id"));
		m.def("get_parameter",
			&get_parameter,
			py::arg("params"),
			py::arg("path"),
			"Return one editable parameter by path.");
		m.def("set_parameter",
			&set_parameter,
			py::arg("params"),
			py::arg("path"),
			py::arg("value"),
			"Set one editable parameter by path.");

		// Bind visualization-neutral result DTOs for the Python viewer adapters.
		py::class_<EntityDescriptor>(m, "EntityDescriptor")
			.def(py::init<>())
			.def_readwrite("id", &EntityDescriptor::id)
			.def_readwrite("key", &EntityDescriptor::key)
			.def_readwrite("display_name", &EntityDescriptor::display_name)
			.def_readwrite("type", &EntityDescriptor::type)
			.def_readwrite("team", &EntityDescriptor::team);

		py::class_<Axis>(m, "Axis")
			.def(py::init<>())
			.def_readwrite("key", &Axis::key)
			.def_readwrite("name", &Axis::name)
			.def_readwrite("unit", &Axis::unit)
			.def_readwrite("kind", &Axis::kind)
			.def_readwrite("values", &Axis::values);

		py::class_<Presentation>(m, "Presentation")
			.def(py::init<>())
			.def_readwrite("group", &Presentation::group)
			.def_readwrite("order", &Presentation::order);

		py::class_<ScalarSeries>(m, "ScalarSeries")
			.def(py::init<>())
			.def_readwrite("entity_id", &ScalarSeries::entity_id)
			.def_readwrite("system", &ScalarSeries::system)
			.def_readwrite("key", &ScalarSeries::key)
			.def_readwrite("name", &ScalarSeries::name)
			.def_readwrite("unit", &ScalarSeries::unit)
			.def_readwrite("axis_key", &ScalarSeries::axis_key)
			.def_readwrite("values", &ScalarSeries::values)
			.def_readwrite("is_static", &ScalarSeries::is_static)
			.def_readwrite("presentation", &ScalarSeries::presentation);

		py::class_<Curve1D>(m, "Curve1D")
			.def(py::init<>())
			.def_readwrite("entity_id", &Curve1D::entity_id)
			.def_readwrite("system", &Curve1D::system)
			.def_readwrite("key", &Curve1D::key)
			.def_readwrite("name", &Curve1D::name)
			.def_readwrite("x_axis", &Curve1D::x_axis)
			.def_readwrite("value_unit", &Curve1D::value_unit)
			.def_readwrite("values", &Curve1D::values)
			.def_readwrite("presentation", &Curve1D::presentation);

		py::class_<MetricSeries>(m, "MetricSeries")
			.def(py::init<>())
			.def_readwrite("key", &MetricSeries::key)
			.def_readwrite("name", &MetricSeries::name)
			.def_readwrite("unit", &MetricSeries::unit)
			.def_readwrite("values", &MetricSeries::values);

		py::class_<MetricTable>(m, "MetricTable")
			.def(py::init<>())
			.def_readwrite("entity_id", &MetricTable::entity_id)
			.def_readwrite("system", &MetricTable::system)
			.def_readwrite("key", &MetricTable::key)
			.def_readwrite("name", &MetricTable::name)
			.def_readwrite("time_axis", &MetricTable::time_axis)
			.def_readwrite("metrics", &MetricTable::metrics)
			.def_readwrite("presentation", &MetricTable::presentation);

		py::class_<VectorSeries3>(m, "VectorSeries3")
			.def(py::init<>())
			.def_readwrite("entity_id", &VectorSeries3::entity_id)
			.def_readwrite("system", &VectorSeries3::system)
			.def_readwrite("key", &VectorSeries3::key)
			.def_readwrite("name", &VectorSeries3::name)
			.def_readwrite("unit", &VectorSeries3::unit)
			.def_readwrite("frame", &VectorSeries3::frame)
			.def_readwrite("axis_key", &VectorSeries3::axis_key)
			.def_readwrite("values", &VectorSeries3::values)
			.def_readwrite("is_static", &VectorSeries3::is_static)
			.def_readwrite("presentation", &VectorSeries3::presentation);

		py::class_<TextSeries>(m, "TextSeries")
			.def(py::init<>())
			.def_readwrite("entity_id", &TextSeries::entity_id)
			.def_readwrite("system", &TextSeries::system)
			.def_readwrite("key", &TextSeries::key)
			.def_readwrite("name", &TextSeries::name)
			.def_readwrite("unit", &TextSeries::unit)
			.def_readwrite("axis_key", &TextSeries::axis_key)
			.def_readwrite("values", &TextSeries::values)
			.def_readwrite("is_static", &TextSeries::is_static)
			.def_readwrite("presentation", &TextSeries::presentation);

		py::class_<ArraySample>(m, "ArraySample")
			.def(py::init<>())
			.def_readwrite("rows", &ArraySample::rows)
			.def_readwrite("columns", &ArraySample::columns)
			.def_readwrite("values", &ArraySample::values)
			.def("to_numpy", [](const ArraySample &sample)
			{
				if ((sample.columns && sample.rows > sample.values.size() / sample.columns) ||
					sample.rows * sample.columns != sample.values.size())
					throw py::value_error("Array sample dimensions do not match values");
				py::array_t<Complex> values({ static_cast<py::ssize_t>(sample.rows),
					static_cast<py::ssize_t>(sample.columns) });
				std::copy(sample.values.begin(), sample.values.end(), values.mutable_data());
				values.attr("setflags")(false);
				return values;
			}, "Copy one frame directly into a read-only NumPy array.");

		py::class_<ArraySeries>(m, "ArraySeries")
			.def(py::init<>())
			.def_readwrite("entity_id", &ArraySeries::entity_id)
			.def_readwrite("system", &ArraySeries::system)
			.def_readwrite("key", &ArraySeries::key)
			.def_readwrite("name", &ArraySeries::name)
			.def_readwrite("unit", &ArraySeries::unit)
			.def_readwrite("axis_key", &ArraySeries::axis_key)
			.def_readwrite("values", &ArraySeries::values)
			.def_readwrite("is_static", &ArraySeries::is_static)
			.def_readwrite("presentation", &ArraySeries::presentation);

		py::class_<GridSeries2D>(m, "GridSeries2D")
			.def(py::init<>())
			.def_readwrite("entity_id", &GridSeries2D::entity_id)
			.def_readwrite("system", &GridSeries2D::system)
			.def_readwrite("key", &GridSeries2D::key)
			.def_readwrite("name", &GridSeries2D::name)
			.def_readwrite("time_axis", &GridSeries2D::time_axis)
			.def_readwrite("x_axis", &GridSeries2D::x_axis)
			.def_readwrite("y_axis", &GridSeries2D::y_axis)
			.def_readwrite("value_unit", &GridSeries2D::value_unit)
			.def_readwrite("rows", &GridSeries2D::rows)
			.def_readwrite("columns", &GridSeries2D::columns)
			.def_readwrite("values", &GridSeries2D::values)
			.def_readwrite("has_display_range", &GridSeries2D::has_display_range)
			.def_readwrite("display_min", &GridSeries2D::display_min)
			.def_readwrite("display_max", &GridSeries2D::display_max)
			.def_readwrite("presentation", &GridSeries2D::presentation);

		py::class_<Result>(m, "Result")
			.def(py::init<>())
			.def_readwrite("entities", &Result::entities)
			.def_readwrite("axes", &Result::axes)
			.def_readwrite("scalars", &Result::scalars)
			.def_readwrite("curves", &Result::curves)
			.def_readwrite("metric_tables", &Result::metric_tables)
			.def_readwrite("vectors", &Result::vectors)
			.def_readwrite("grid_series", &Result::grid_series)
			.def_readwrite("texts", &Result::texts)
			.def_readwrite("arrays", &Result::arrays);

		// Expose the simulation as the single C++ execution entry point.
		m.def("run_sim",
			&run_sim,
			py::arg("params"),
			py::call_guard<py::gil_scoped_release>(),
			"Run the simulation with the given parameters.");
	}

} // namespace apogee

// Python requires its module entry point at global scope.
PYBIND11_MODULE(apogee, m)
{
	apogee::bind_module(m);
}
