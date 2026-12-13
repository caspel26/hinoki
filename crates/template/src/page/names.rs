//! The name grammar of template, stylesheet and asset files (design §4.4,
//! §6.1, §6.2, §10), and the component names of `components/` files.
//!
//! A file name inside a theme, an override directory or an app templates
//! directory is relative: parts of ASCII letters, digits, `_` and `-`,
//! separated by `/`, the last one ending in its extension. So `..`, `.`, a
//! leading `/`, a backslash, an empty part, a drive (`C:`) and any other
//! character are refused, and nothing outside the root can be named.

use crate::page::error::{Code, Issue};

/// The most `/`-separated parts of a file name.
pub const MAX_PARTS: usize = 8;
/// The longest part of a file name, in bytes.
pub const MAX_PART_BYTES: usize = 64;

/// The extensions an asset of a theme may have, compared without case
/// (design §6.1).
pub const ASSET_EXTENSIONS: [&str; 11] = [
    "css", "woff", "woff2", "png", "jpg", "jpeg", "webp", "gif", "ico", "avif", "svg",
];

/// The kind of file a name is checked for.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FileKind {
    /// A component template: `.html`.
    Template,
    /// A stylesheet listed in `theme.toml`: `.css`.
    Stylesheet,
    /// A file of a theme's `assets/`: one of `ASSET_EXTENSIONS`.
    Asset,
}

/// The old file names of the built-in components and their component
/// names (design §7), read only from an override directory (§8).
pub const LEGACY_NAMES: [(&str, &str); 30] = [
    ("page", "AdminPage"),
    ("auth", "AdminAuth"),
    ("document", "UiDocument"),
    ("shell", "AdminShell"),
    ("sidebar", "AdminSidebar"),
    ("topbar", "AdminTopbar"),
    ("navitem", "AdminNavItem"),
    ("tab", "AdminTab"),
    ("toolbar", "AdminToolbar"),
    ("usercard", "AdminUserCard"),
    ("pageheader", "PageHeader"),
    ("notice", "Notice"),
    ("drawer", "AdminDrawer"),
    ("form", "AdminForm"),
    ("field", "AdminField"),
    ("fieldset", "AdminFieldset"),
    ("confirm", "AdminConfirm"),
    ("search", "AdminSearch"),
    ("table", "AdminTable"),
    ("pagination", "AdminPagination"),
    ("card", "Panel"),
    ("cards", "Cards"),
    ("datatable", "DataTable"),
    ("empty", "Empty"),
    ("stats", "Stats"),
    ("statcard", "StatCard"),
    ("badge", "Badge"),
    ("avatar", "Avatar"),
    ("activity", "Activity"),
    ("event", "Event"),
];

impl FileKind {
    fn what(self) -> &'static str {
        match self {
            FileKind::Template => "template",
            FileKind::Stylesheet => "stylesheet",
            FileKind::Asset => "file",
        }
    }

    fn ending(self) -> &'static str {
        match self {
            FileKind::Template => ".html",
            FileKind::Stylesheet => ".css",
            FileKind::Asset => "an allowed extension",
        }
    }

    fn allows(self, extension: &str) -> bool {
        match self {
            FileKind::Template => extension == "html",
            FileKind::Stylesheet => extension == "css",
            FileKind::Asset => ASSET_EXTENSIONS
                .iter()
                .any(|allowed| extension.eq_ignore_ascii_case(allowed)),
        }
    }
}

fn invalid(message: String) -> Issue {
    Issue::new(Code::InvalidName, None, message)
}

fn is_part(part: &str) -> bool {
    !part.is_empty()
        && part.len() <= MAX_PART_BYTES
        && part
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

/// Why a name is outside the grammar, when a specific reason applies.
fn reason(name: &str) -> &'static str {
    if name.starts_with('/') {
        "; an absolute name is refused"
    } else if name.contains('\\') {
        "; a backslash is refused"
    } else if name.split('/').any(|part| part == "..") {
        "; '..' is refused"
    } else if name.split('/').count() > MAX_PARTS {
        "; it has too many parts"
    } else {
        ""
    }
}

/// Whether `name` is parts and a last part `stem.extension`, and its
/// extension.
fn split(name: &str) -> Option<&str> {
    let parts: Vec<&str> = name.split('/').collect();
    let (last, dirs) = parts.split_last()?;
    let (stem, extension) = last.rsplit_once('.')?;
    let fits = parts.len() <= MAX_PARTS
        && last.len() <= MAX_PART_BYTES
        && dirs.iter().all(|part| is_part(part))
        && is_part(stem);
    fits.then_some(extension)
}

/// Checks a relative file name of `kind`.
pub fn file_name(name: &str, kind: FileKind) -> Result<(), Issue> {
    let extension = split(name).filter(|ext| !ext.is_empty() && is_part(ext));
    match extension {
        Some(ext) if kind.allows(ext) => Ok(()),
        Some(_) if kind == FileKind::Asset => Err(invalid(format!(
            "{name}: this file type is refused in a theme; allowed: {}",
            ASSET_EXTENSIONS.join(", ")
        ))),
        _ => Err(invalid(format!(
            "{name}: a {} name is letters, digits, _ and - in /-separated parts, ending in {}{}",
            kind.what(),
            kind.ending(),
            reason(name)
        ))),
    }
}

/// The component a `components/` file defines: `components/Badge.html` is
/// `Badge`. With `legacy`, an old file name (`components/shell.html`) is its
/// component (`AdminShell`).
pub fn component_file(name: &str, legacy: bool) -> Result<String, Issue> {
    file_name(name, FileKind::Template)?;
    let stem = name
        .strip_prefix("components/")
        .and_then(|rest| rest.strip_suffix(".html"))
        .filter(|stem| !stem.contains('/'));
    let Some(stem) = stem else {
        return Err(invalid(format!(
            "{name}: a component file sits directly in components/, such as \
             components/Badge.html"
        )));
    };
    if let Some((_, new)) = LEGACY_NAMES.iter().find(|(old, _)| *old == stem) {
        if legacy {
            return Ok((*new).to_owned());
        }
        return Err(invalid(format!(
            "{name}: an old file name is read only in an override directory; name it \
             components/{new}.html"
        )));
    }
    let named = stem.starts_with(|c: char| c.is_ascii_uppercase())
        && stem.bytes().all(|b| b.is_ascii_alphanumeric());
    if !named {
        return Err(invalid(format!(
            "{name}: a component file is named after its component, with an uppercase first \
             letter and letters and digits (components/Badge.html)"
        )));
    }
    Ok(stem.to_owned())
}
