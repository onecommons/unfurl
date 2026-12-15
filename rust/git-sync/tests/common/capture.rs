// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Warnings a test logs, captured through one global subscriber per test
//! binary that routes each event to the capture of the thread it was
//! emitted on: for a `#[tokio::test]` on the current-thread runtime, every
//! task the test spawns, but not `spawn_blocking` work or another
//! runtime's threads.

use std::cell::RefCell;
use std::sync::{Arc, Mutex, Once};

use tracing_subscriber::layer::SubscriberExt;

/// A warning's target, its message, and its fields as name and value.
#[derive(Clone, Debug)]
pub struct Warning {
    pub target: String,
    pub message: String,
    pub fields: Vec<(String, String)>,
}

/// The warnings logged on a thread while a [`Capturing`] guard from
/// [`Warnings::capture`] lives.
#[derive(Clone, Default)]
pub struct Warnings(Arc<Mutex<Vec<Warning>>>);

/// Routes this thread's warnings to a [`Warnings`] until dropped, then to
/// the capture it replaced, if any.
pub struct Capturing {
    previous: Option<Warnings>,
}

thread_local! {
    static CURRENT: RefCell<Option<Warnings>> = const { RefCell::new(None) };
}

impl Warnings {
    /// Capture this thread's warnings until the guard drops.
    pub fn capture(&self) -> Capturing {
        install();
        let previous = CURRENT.with(|c| c.borrow_mut().replace(self.clone()));
        Capturing { previous }
    }

    /// Every warning captured so far.
    pub fn all(&self) -> Vec<Warning> {
        self.0.lock().expect("lock").clone()
    }

    /// The fields of each warning captured with `message`.
    pub fn with(&self, message: &str) -> Vec<Vec<(String, String)>> {
        self.all()
            .into_iter()
            .filter(|w| w.message == message)
            .map(|w| w.fields)
            .collect()
    }
}

impl Drop for Capturing {
    fn drop(&mut self) {
        let previous = self.previous.take();
        CURRENT.with(|c| *c.borrow_mut() = previous);
    }
}

/// Install the routing subscriber as the global default, once per binary.
fn install() {
    static INSTALL: Once = Once::new();
    INSTALL.call_once(|| {
        tracing::subscriber::set_global_default(tracing_subscriber::registry().with(Route))
            .expect("no other global subscriber in a test binary that captures warnings");
    });
}

/// The layer that hands each warning to its thread's capture.
struct Route;

impl<S: tracing::Subscriber> tracing_subscriber::Layer<S> for Route {
    fn on_event(&self, e: &tracing::Event<'_>, _: tracing_subscriber::layer::Context<'_, S>) {
        if *e.metadata().level() != tracing::Level::WARN {
            return;
        }
        let Some(warnings) = CURRENT.with(|c| c.borrow().clone()) else {
            return;
        };
        let mut fields = Fields(Vec::new(), String::new());
        e.record(&mut fields);
        warnings.0.lock().expect("lock").push(Warning {
            target: e.metadata().target().to_string(),
            message: fields.1,
            fields: fields.0,
        });
    }
}

/// An event's fields, and its message.
struct Fields(Vec<(String, String)>, String);

impl tracing::field::Visit for Fields {
    fn record_debug(&mut self, field: &tracing::field::Field, value: &dyn std::fmt::Debug) {
        let value = format!("{value:?}");
        match field.name() {
            "message" => self.1 = value,
            name => self.0.push((name.to_string(), value)),
        }
    }

    fn record_str(&mut self, field: &tracing::field::Field, value: &str) {
        match field.name() {
            "message" => self.1 = value.to_string(),
            name => self.0.push((name.to_string(), value.to_string())),
        }
    }
}
