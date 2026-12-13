//! Composition of page components: resolution by (name, level), `use parent`
//! and its forwarding, cycles, the depth limit of 16 and the expanded-size cap
//! of 1,000,000 nodes (design §4.3, §6.4, §9.4, §12).

use hinoki_template::page::{compile, Code, Composition, Library, PageError};
use hinoki_template::Pos;

const LEVELS: [&str; 3] = ["theme ledger", "app templates", "built-in"];

/// A library of `(name, level, source)` components, each in a file named
/// after its level and name.
fn library(components: &[(&str, usize, &str)]) -> Library {
    let mut library = Library::new(LEVELS.iter().map(|l| (*l).to_owned()).collect());
    for (name, level, src) in components {
        let file = format!("L{level}/{name}.html");
        let template = compile(&file, src).unwrap_or_else(|e| panic!("{e}"));
        assert!(library.add(name, *level, template), "{name}@{level}");
    }
    library
}

fn composed(components: &[(&str, usize, &str)]) -> Composition {
    library(components)
        .compose()
        .unwrap_or_else(|errors| panic!("{errors:?}"))
}

fn errors(components: &[(&str, usize, &str)]) -> Vec<PageError> {
    match library(components).compose() {
        Ok(_) => panic!("composed"),
        Err(errors) => errors,
    }
}

fn only(components: &[(&str, usize, &str)]) -> (String, Code, String) {
    let errors = errors(components);
    assert_eq!(errors.len(), 1, "{errors:?}");
    let issue = &errors[0].problems[0];
    (errors[0].to_string(), issue.code, issue.message.clone())
}

fn key(name: &str, level: usize) -> (String, usize) {
    (name.to_owned(), level)
}

#[test]
fn a_use_resolves_at_the_top_level_and_parent_at_the_next_level_down() {
    let composition = composed(&[
        ("Page", 1, "{% use Badge /%}"),
        ("Badge", 0, "{% use parent /%}"),
        ("Badge", 2, "<b>built in</b>"),
    ]);
    let calls: Vec<_> = composition
        .calls
        .iter()
        .map(|call| (call.caller.clone(), call.callee.clone()))
        .collect();
    assert!(calls.contains(&(key("Page", 1), key("Badge", 0))));
    // Level 1 has no Badge: parent skips to the built-in.
    assert!(calls.contains(&(key("Badge", 0), key("Badge", 2))));
}

#[test]
fn an_unknown_component_is_refused_with_a_suggestion() {
    let (shown, code, _) = only(&[
        ("Shell", 0, "<nav>\n  {% use Pil /%}</nav>"),
        ("Pill", 2, "<a>x</a>"),
    ]);
    assert_eq!(code, Code::UnknownComponent);
    assert_eq!(
        shown,
        "L0/Shell.html:2:6: {% use Pil /%}: no component named Pil; did you mean Pill? (looked \
         in theme ledger, app templates, built-in)"
    );
}

#[test]
fn use_parent_at_the_last_level_is_refused() {
    let (shown, code, _) = only(&[("Document", 2, "{% use parent %}x{% enduse %}")]);
    assert_eq!(code, Code::NoParent);
    assert_eq!(
        shown,
        "L2/Document.html:1:4: {% use parent %} at the last level: no component Document below \
         the built-in one"
    );
}

#[test]
fn cycles_are_refused_with_their_chain() {
    let (shown, code, _) = only(&[("A", 0, "<p>\n{% use B /%}</p>"), ("B", 0, "{% use A /%}")]);
    assert_eq!(code, Code::ComponentCycle);
    assert_eq!(shown, "L0/A.html:2:4: component cycle: A -> B -> A");
    let (_, _, message) = only(&[("A", 1, "{% use A /%}")]);
    assert_eq!(message, "component cycle: A -> A");
}

#[test]
fn a_cycle_through_use_parent_and_a_name_is_refused_with_levels() {
    let (shown, code, _) = only(&[
        ("Panel", 0, "{% use parent %}{{ children }}{% enduse %}"),
        ("Panel", 1, "<div>{% use Panel /%}</div>"),
    ]);
    assert_eq!(code, Code::ComponentCycle);
    assert_eq!(
        shown,
        "L0/Panel.html:1:4: component cycle: Panel@theme ledger -> Panel@app templates (use \
         parent) -> Panel@theme ledger"
    );
}

#[test]
fn a_component_that_only_uses_a_cycle_is_not_reported_twice() {
    let errors = errors(&[
        ("Page", 0, "{% use A /%}"),
        ("A", 0, "{% use B /%}"),
        ("B", 0, "{% use A /%}"),
    ]);
    assert_eq!(errors.len(), 1);
    assert_eq!(errors[0].problems[0].code, Code::ComponentCycle);
}

/// `C0` uses `C1` ... uses `C{edges}`, which uses nothing.
fn chain(edges: usize) -> Vec<(String, usize, String)> {
    (0..=edges)
        .map(|i| {
            let src = if i < edges {
                format!("<div>{{% use C{} /%}}</div>", i + 1)
            } else {
                "<p>leaf</p>".to_owned()
            };
            (format!("C{i}"), 1, src)
        })
        .collect()
}

fn borrowed(owned: &[(String, usize, String)]) -> Vec<(&str, usize, &str)> {
    owned
        .iter()
        .map(|(n, l, s)| (n.as_str(), *l, s.as_str()))
        .collect()
}

#[test]
fn components_nest_sixteen_levels_and_not_seventeen() {
    let sixteen = chain(16);
    let composition = composed(&borrowed(&sixteen));
    assert_eq!(composition.depths[&key("C0", 1)], 16);
    let seventeen = chain(17);
    let errors = errors(&borrowed(&seventeen));
    assert_eq!(errors.len(), 1);
    let issue = &errors[0].problems[0];
    assert_eq!(issue.code, Code::ComponentsTooDeep);
    assert_eq!(errors[0].template, "L1/C0.html");
    assert_eq!(issue.at, Some(Pos { line: 1, column: 9 }));
    assert_eq!(
        issue.message,
        "components are nested more than 16 levels: C0 -> C1 -> C2 -> C3 -> ... -> C14 -> C15 \
         -> C16 -> C17"
    );
}

#[test]
fn depth_counts_use_parent_and_components_placed_through_sections() {
    let composition = composed(&[
        ("Page", 1, "{% use Frame %}{% use Leaf /%}{% enduse %}"),
        (
            "Frame",
            1,
            "<div>{% use Box %}{{ children }}{% enduse %}</div>",
        ),
        ("Box", 0, "{% use parent %}{{ children }}{% enduse %}"),
        ("Box", 1, "<section>{{ children }}</section>"),
        ("Leaf", 1, "<i>x</i>"),
    ]);
    // Page -> Frame -> Box@0 -> Box@1 (use parent) -> Leaf, placed as the
    // children of Page's body inside Box@1.
    assert_eq!(composition.depths[&key("Page", 1)], 4);
    assert_eq!(composition.depths[&key("Frame", 1)], 2);
}

/// `{% use Name %}` nested `levels` deep around a body of one text node.
fn nested(name: &str, levels: usize) -> String {
    format!(
        "{}x{}",
        format!("{{% use {name} %}}").repeat(levels),
        "{% enduse %}".repeat(levels)
    )
}

#[test]
fn twice_nested_sixteen_levels_is_counted_multiplicatively() {
    let page = nested("Twice", 16);
    let composition = composed(&[
        ("Twice", 1, "{{ children }}{{ children }}"),
        ("Page", 1, &page),
    ]);
    // S(0) = 1, S(k) = 1 + 2 S(k - 1): 2^17 - 1.
    assert_eq!(composition.sizes[&key("Page", 1)], 131_071);
}

#[test]
fn a_page_that_expands_past_a_million_nodes_is_refused_with_the_chain() {
    let ten = "{{ children }}".repeat(10);
    let page = nested("Ten", 6);
    let errors = errors(&[("Ten", 1, &ten), ("Page", 1, &page)]);
    assert_eq!(errors.len(), 1);
    assert_eq!(errors[0].template, "L1/Page.html");
    let issue = &errors[0].problems[0];
    assert_eq!(issue.code, Code::TooManyExpandedNodes);
    assert_eq!(
        issue.message,
        "the page Page expands to more than 1000000 nodes: Ten places children 10 times, \
         nested 6 levels (L1/Page.html:1:4 ... L1/Page.html:1:69)"
    );
    let five = nested("Ten", 5);
    let composition = composed(&[("Ten", 1, &ten), ("Page", 1, &five)]);
    assert_eq!(composition.sizes[&key("Page", 1)], 111_111);
}

#[test]
fn the_expanded_size_cap_is_exactly_one_million() {
    let thousand = "{{ children }}".repeat(1000);
    let side = "{{ a }}".repeat(999);
    let at_cap = format!("{side}{{% use K %}}{side}{{% enduse %}}");
    let composition = composed(&[("K", 1, &thousand), ("Page", 1, &at_cap)]);
    assert_eq!(composition.sizes[&key("Page", 1)], 1_000_000);
    let over = format!("{at_cap}{{{{ a }}}}");
    let errors = errors(&[("K", 1, &thousand), ("Page", 1, &over)]);
    assert_eq!(errors[0].problems[0].code, Code::TooManyExpandedNodes);
}

#[test]
fn a_placement_in_a_loop_counts_once() {
    let composition = composed(&[
        ("Rows", 1, "{% for r in rows %}{{ children }}{% endfor %}"),
        ("Page", 1, "{% use Rows rows=v %}<p>x</p>{% enduse %}"),
    ]);
    // Page: the use (1) + Rows (the for (1) + children once (1)).
    assert_eq!(composition.sizes[&key("Page", 1)], 3);
}

#[test]
fn use_parent_forwards_what_the_override_does_not_give() {
    let components = [
        (
            "Document",
            2,
            "<html>{{ scripts }}{{ children }}{{ footer }}</html>",
        ),
        (
            "Document",
            0,
            "{% use parent %}{{ children }}{% section footer %}<footer>x</footer>\
             {% endsection %}{% enduse %}",
        ),
        (
            "Page",
            1,
            "{% use Document %}{% section scripts %}{{ s }}{{ s }}{{ s }}{{ s }}{{ s }}\
             {% endsection %}body{% enduse %}",
        ),
    ];
    let composition = composed(&components);
    let call = composition
        .calls
        .iter()
        .find(|call| call.caller == key("Document", 0))
        .expect("the use parent call");
    assert_eq!(call.callee, key("Document", 2));
    // The override never mentions scripts; it still reaches the built-in.
    assert_eq!(call.forwarded, ["scripts"]);
    // Page: 6 nodes of its own and the two documents, plus its five-value
    // scripts section, which only forwarding carries to the built-in.
    assert_eq!(composition.sizes[&key("Page", 1)], 11);
    let given = composed(&[
        components[0],
        (
            "Document",
            0,
            "{% use parent scripts=other %}{{ children }}{% enduse %}",
        ),
    ]);
    let call = &given.calls[0];
    assert_eq!(call.forwarded, ["footer"]);
}

#[test]
fn every_component_is_checked_and_problems_name_their_file() {
    let errors = errors(&[
        ("A", 0, "{% use Nope /%}"),
        ("B", 1, "{% use Nada /%}\n{% use Zip /%}"),
    ]);
    let files: Vec<_> = errors.iter().map(|e| e.template.as_str()).collect();
    assert_eq!(files, ["L0/A.html", "L1/B.html"]);
    assert_eq!(errors[1].problems.len(), 2);
}

#[test]
fn a_library_refuses_a_level_it_does_not_have_or_a_second_template() {
    let mut library = Library::new(vec!["app".to_owned()]);
    let template = || compile("x.html", "x").unwrap();
    assert!(library.add("X", 0, template()));
    assert!(!library.add("X", 0, template()));
    assert!(!library.add("Y", 1, template()));
}
