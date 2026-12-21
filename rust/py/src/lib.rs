// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! `unfurl._rust`: Unfurl's Rust code, as one Python extension module. Each
//! part is a cargo feature, so a build can leave any out.

use pyo3::prelude::*;

#[cfg(feature = "cloudmap-sync")]
mod cloudmap;
#[cfg(feature = "yaml")]
mod yaml;

/// Adds one feature's functions and classes to the module.
type AddPart = fn(&Bound<'_, PyModule>) -> PyResult<()>;

/// The parts this build has.
const PARTS: &[AddPart] = &[
    #[cfg(feature = "solver")]
    add_solver,
    #[cfg(feature = "cloudmap-sync")]
    cloudmap::add,
    #[cfg(feature = "yaml")]
    yaml::add,
];

// PyO3 0.28 made modules GIL-free by default; nobody has checked this one on
// free-threaded Python
#[pymodule(gil_used = true)]
#[pyo3(name = "_rust")]
fn unfurl_py(m: &Bound<'_, PyModule>) -> PyResult<()> {
    // sqlx logs every statement at debug; its warnings (slow statements) stay
    pyo3_log::Logger::default()
        .filter_target("sqlx::query".to_owned(), log::LevelFilter::Warn)
        .install()
        .expect("no other logger is installed");
    for add in PARTS {
        add(m)?;
    }
    Ok(())
}

/// The TOSCA topology solver: see `unfurl/solver.py`.
#[cfg(feature = "solver")]
fn add_solver(m: &Bound<'_, PyModule>) -> PyResult<()> {
    use tosca_solver::{
        Constraint, CriteriaTerm, Field, FieldValue, QueryType, SimpleValue, ToscaValue,
    };
    m.add_function(wrap_pyfunction!(tosca_solver::solve, m)?)?;
    m.add_function(wrap_pyfunction!(tosca_solver::regex_match_exact, m)?)?;
    m.add_function(wrap_pyfunction!(tosca_solver::make_pattern_constraint, m)?)?;
    m.add_class::<CriteriaTerm>()?;
    m.add_class::<SimpleValue>()?;
    m.add_class::<ToscaValue>()?;
    m.add_class::<Constraint>()?;
    m.add_class::<Field>()?;
    m.add_class::<FieldValue>()?;
    m.add_class::<QueryType>()?;
    Ok(())
}
