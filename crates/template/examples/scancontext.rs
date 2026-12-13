//! Reads literal html prefixes, one hex-encoded UTF-8 line each, and prints
//! where `HtmlScanner::page()` places a value after each: `text`, `comment`,
//! `attr <name>` or `refused`. `tests/templatediff.py` compares the answers
//! with html5lib.

use std::io::{self, BufRead, Write};

use hinoki_template::HtmlScanner;

fn decode(line: &str) -> Option<String> {
    let bytes = (0..line.len())
        .step_by(2)
        .map(|at| u8::from_str_radix(line.get(at..at + 2)?, 16).ok())
        .collect::<Option<Vec<u8>>>()?;
    String::from_utf8(bytes).ok()
}

fn place(prefix: &str) -> String {
    let mut scanner = HtmlScanner::page();
    scanner.feed(prefix);
    match scanner.slot() {
        None => "refused".to_owned(),
        Some(_) if scanner.in_comment() => "comment".to_owned(),
        Some(_) => match scanner.quoted_value() {
            Some((attr, _, _)) => format!("attr {attr}"),
            None => "text".to_owned(),
        },
    }
}

fn main() -> io::Result<()> {
    let stdout = io::stdout();
    let mut out = stdout.lock();
    for line in io::stdin().lock().lines() {
        let answer = decode(line?.trim()).map_or_else(|| "bad input".to_owned(), |p| place(&p));
        writeln!(out, "{answer}")?;
    }
    Ok(())
}
