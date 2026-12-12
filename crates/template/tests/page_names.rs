//! The name grammar of template, stylesheet and asset files, component file
//! names, and composition through a `Loader` (design §4.4, §6.1, §6.4, §9.4,
//! §10, §12).

use std::cell::RefCell;
use std::collections::BTreeMap;

use hinoki_template::page::names::{component_file, file_name, FileKind};
use hinoki_template::page::{
    compile, compose, Code, Loader, PageError, PageTemplate, MAX_COMPONENTS,
};

fn refused(name: &str, kind: FileKind) -> String {
    match file_name(name, kind) {
        Ok(()) => panic!("{name}: accepted"),
        Err(issue) => {
            assert_eq!(issue.code, Code::InvalidName, "{name}");
            assert_eq!(issue.at, None);
            issue.message
        }
    }
}

#[test]
fn template_names_are_relative_parts_of_letters_digits_underscore_and_dash() {
    for name in [
        "components/Badge.html",
        "components/admin/Row-2_x.html",
        "x.html",
    ] {
        assert_eq!(file_name(name, FileKind::Template), Ok(()), "{name}");
    }
}

#[test]
fn dot_dot_an_absolute_name_and_a_backslash_are_refused_with_the_reason() {
    assert_eq!(
        refused("components/../x.html", FileKind::Template),
        "components/../x.html: a template name is letters, digits, _ and - in /-separated parts, \
         ending in .html; '..' is refused"
    );
    assert_eq!(
        refused("/etc/x.html", FileKind::Template),
        "/etc/x.html: a template name is letters, digits, _ and - in /-separated parts, ending \
         in .html; an absolute name is refused"
    );
    assert_eq!(
        refused("components\\x.html", FileKind::Template),
        "components\\x.html: a template name is letters, digits, _ and - in /-separated parts, \
         ending in .html; a backslash is refused"
    );
}

#[test]
fn every_other_shape_is_refused() {
    let long = format!("{}.html", "a".repeat(65));
    let deep = format!("{}x.html", "a/".repeat(8));
    for name in [
        "",
        "./x.html",
        "components//x.html",
        "components/x.htm",
        "components/x.HTML",
        "components/.x.html",
        "components/x.y.html",
        "components/x y.html",
        "C:/x.html",
        "componentš/x.html",
        "components/",
        "x.html/",
        "~/x.html",
        long.as_str(),
        deep.as_str(),
    ] {
        refused(name, FileKind::Template);
    }
    let eight = "a/".repeat(7) + "x.html";
    assert_eq!(file_name(&eight, FileKind::Template), Ok(()));
}

#[test]
fn stylesheets_end_in_css() {
    assert_eq!(file_name("theme.css", FileKind::Stylesheet), Ok(()));
    assert_eq!(
        refused("../x.css", FileKind::Stylesheet),
        "../x.css: a stylesheet name is letters, digits, _ and - in /-separated parts, ending in \
         .css; '..' is refused"
    );
    refused("theme.html", FileKind::Stylesheet);
}

#[test]
fn assets_are_limited_to_the_allowlist_without_case() {
    for name in [
        "assets/inter.woff2",
        "assets/logo.SVG",
        "assets/a.jpeg",
        "assets/b.css",
    ] {
        assert_eq!(file_name(name, FileKind::Asset), Ok(()), "{name}");
    }
    assert_eq!(
        refused("assets/app.js", FileKind::Asset),
        "assets/app.js: this file type is refused in a theme; allowed: css, woff, woff2, png, \
         jpg, jpeg, webp, gif, ico, avif, svg"
    );
    for name in [
        "assets/a.mjs",
        "assets/a.html",
        "assets/a.xml",
        "assets/noext",
        "assets/a.wasm",
        "assets/a.json",
        "assets/a.svg.js",
    ] {
        refused(name, FileKind::Asset);
    }
}

#[test]
fn a_components_file_is_named_after_its_component() {
    assert_eq!(
        component_file("components/Badge.html", false),
        Ok("Badge".to_owned())
    );
    assert_eq!(
        component_file("components/AdminShell2.html", false),
        Ok("AdminShell2".to_owned())
    );
    let lower = component_file("components/mylayout.html", true).expect_err("lowercase");
    assert_eq!(lower.code, Code::InvalidName);
    assert_eq!(
        lower.message,
        "components/mylayout.html: a component file is named after its component, with an \
         uppercase first letter and letters and digits (components/Badge.html)"
    );
    for name in [
        "components/Admin/Shell.html",
        "Badge.html",
        "components/Ba_dge.html",
        "components/../Badge.html",
        "other/Badge.html",
    ] {
        assert!(component_file(name, true).is_err(), "{name}");
    }
}

#[test]
fn old_file_names_are_read_only_where_legacy_names_are_allowed() {
    assert_eq!(
        component_file("components/shell.html", true),
        Ok("AdminShell".to_owned())
    );
    assert_eq!(
        component_file("components/card.html", true),
        Ok("Panel".to_owned())
    );
    assert_eq!(
        component_file("components/shell.html", false)
            .expect_err("legacy outside an override")
            .message,
        "components/shell.html: an old file name is read only in an override directory; name it \
         components/AdminShell.html"
    );
}

/// A loader over sources in memory that records every load.
struct Sources {
    levels: Vec<String>,
    files: BTreeMap<(String, usize), String>,
    listed: Vec<(String, usize)>,
    loads: RefCell<Vec<(String, usize)>>,
}

impl Sources {
    fn new(files: &[(&str, usize, &str)], listed: &[(&str, usize)]) -> Self {
        Self {
            levels: vec!["theme".to_owned(), "app".to_owned(), "built-in".to_owned()],
            files: files
                .iter()
                .map(|(n, l, s)| (((*n).to_owned(), *l), (*s).to_owned()))
                .collect(),
            listed: listed.iter().map(|(n, l)| ((*n).to_owned(), *l)).collect(),
            loads: RefCell::new(Vec::new()),
        }
    }
}

impl Loader for Sources {
    fn levels(&self) -> Vec<String> {
        self.levels.clone()
    }

    fn listed(&self) -> Vec<(String, usize)> {
        self.listed.clone()
    }

    fn load(&self, name: &str, level: usize) -> Result<Option<PageTemplate>, PageError> {
        self.loads.borrow_mut().push((name.to_owned(), level));
        let Some(src) = self.files.get(&(name.to_owned(), level)) else {
            return Ok(None);
        };
        compile(&format!("L{level}/{name}.html"), src).map(Some)
    }
}

fn messages(errors: &[PageError]) -> Vec<String> {
    errors.iter().flat_map(PageError::lines).collect()
}

#[test]
fn composition_loads_each_name_once_through_the_levels_on_demand() {
    let sources = Sources::new(
        &[
            ("Page", 1, "{% use Badge /%}{% use Badge /%}"),
            ("Badge", 2, "<b>x</b>"),
            ("Unused", 2, "<i>y</i>"),
        ],
        &[("Page", 1)],
    );
    let composition = compose(&sources).unwrap_or_else(|e| panic!("{e:?}"));
    assert_eq!(composition.calls.len(), 2);
    let loads = sources.loads.borrow();
    let shown: Vec<String> = loads.iter().map(|(n, l)| format!("{n}@{l}")).collect();
    assert_eq!(shown, ["Page@1", "Badge@0", "Badge@1", "Badge@2"]);
}

#[test]
fn unresolved_names_do_not_stop_cycles_and_limits_from_being_checked() {
    let deep: Vec<(String, usize, String)> = (0..=17)
        .map(|i| {
            let src = match i < 17 {
                true => format!("<div>{{% use D{} /%}}</div>", i + 1),
                false => "<p>leaf</p>".to_owned(),
            };
            (format!("D{i}"), 1, src)
        })
        .collect();
    let mut files: Vec<(&str, usize, &str)> = vec![
        ("A", 0, "{% use B /%}"),
        ("B", 0, "{% use A /%}"),
        ("C", 0, "{% use Nope /%}"),
    ];
    files.extend(deep.iter().map(|(n, l, s)| (n.as_str(), *l, s.as_str())));
    let sources = Sources::new(&files, &[("A", 0), ("C", 0), ("D0", 1)]);
    let errors = compose(&sources).expect_err("three problems");
    let codes: Vec<Code> = errors
        .iter()
        .flat_map(|e| e.problems.iter().map(|issue| issue.code))
        .collect();
    assert!(codes.contains(&Code::UnknownComponent), "{codes:?}");
    assert!(codes.contains(&Code::ComponentCycle), "{codes:?}");
    assert!(codes.contains(&Code::ComponentsTooDeep), "{codes:?}");
}

#[test]
fn a_template_that_does_not_compile_is_reported_once_and_not_as_unknown() {
    let sources = Sources::new(
        &[("Page", 1, "{% use Bad /%}"), ("Bad", 2, "{% if x %}")],
        &[("Page", 1)],
    );
    let errors = compose(&sources).expect_err("a broken component");
    assert_eq!(
        messages(&errors),
        ["L2/Bad.html:1:4: {% if %} opened here is never closed; add {% endif %}"]
    );
}

#[test]
fn a_mixed_parent_and_name_cycle_is_refused_through_a_loader() {
    let sources = Sources::new(
        &[
            ("Panel", 0, "{% use parent %}{{ children }}{% enduse %}"),
            ("Panel", 1, "<div>{% use Inner /%}</div>"),
            ("Inner", 2, "<p>{% use Panel %}x{% enduse %}</p>"),
        ],
        &[("Panel", 0)],
    );
    let errors = compose(&sources).expect_err("a cycle");
    assert_eq!(
        messages(&errors),
        [
            "L0/Panel.html:1:4: component cycle: Panel@theme -> Panel@app (use parent) -> \
          Inner@built-in -> Panel@theme"
        ]
    );
}

/// A loader that makes `C{i}` use `C{i + 1}` without end.
struct Endless;

impl Loader for Endless {
    fn levels(&self) -> Vec<String> {
        vec!["app".to_owned()]
    }

    fn listed(&self) -> Vec<(String, usize)> {
        vec![("C0".to_owned(), 0)]
    }

    fn load(&self, name: &str, _level: usize) -> Result<Option<PageTemplate>, PageError> {
        let next: usize = name[1..].parse().unwrap_or(0) + 1;
        compile(
            &format!("{name}.html"),
            &format!("<i>{{% use C{next} /%}}</i>"),
        )
        .map(Some)
    }
}

#[test]
fn a_composition_loads_a_bounded_number_of_components() {
    let errors = compose(&Endless).expect_err("too many components");
    let found: Vec<&str> = errors
        .iter()
        .flat_map(|e| e.problems.iter())
        .filter(|issue| issue.code == Code::TooManyComponents)
        .map(|issue| issue.message.as_str())
        .collect();
    assert_eq!(
        found,
        [format!(
            "more than {MAX_COMPONENTS} components are reached from the listed ones; a page is \
             composed of fewer"
        )]
    );
}
