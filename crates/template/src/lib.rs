//! The template core shared by Hinoki's template engines: the html context
//! scanner, the problems a template can have and their positions, the fixed
//! limits, and html escaping. Pure Rust, no Python types.

#![forbid(unsafe_code)]

pub mod error;
pub mod escape;
pub mod limits;
pub mod scanner;

pub use error::{Part, Pos, Problem, Problems, Reason, TemplateError};
pub use scanner::{safe_address, HtmlEvent, HtmlScanner};
