//! The template core shared by Hinoki's template engines: the lexer and the
//! parser of each dialect, the html context scanner and the check of where
//! each value sits, the problems a template can have and their positions, the
//! fixed limits, and html escaping. Pure Rust, no Python types.

#![forbid(unsafe_code)]

pub mod context;
pub mod error;
pub mod escape;
pub mod lexer;
pub mod limits;
pub mod page;
pub mod parser;
pub mod scanner;

pub use error::{Part, Pos, Problem, Problems, Reason, TemplateError};
pub use lexer::Dialect;
pub use scanner::{safe_address, HtmlEvent, HtmlScanner};
