//! The page dialect's tags, scopes, reserved words and lexical rules.

use hinoki_template::page::{compile, Code, Node, PageError, PageTemplate};
use hinoki_template::Pos;

fn ok(src: &str) -> PageTemplate {
    compile("t.html", src).unwrap_or_else(|error| panic!("{src}: {error}"))
}

fn err(src: &str) -> PageError {
    match compile("t.html", src) {
        Ok(_) => panic!("{src}: compiled"),
        Err(error) => error,
    }
}

fn codes(src: &str) -> Vec<Code> {
    err(src).problems.iter().map(|issue| issue.code).collect()
}

fn first_message(src: &str) -> String {
    err(src).problems[0].message.clone()
}

fn at(line: u32, column: u32) -> Option<Pos> {
    Some(Pos { line, column })
}

#[test]
fn if_elif_else_build_one_branch_each_with_not() {
    let template = ok("{% if a %}1{% elif not b.c %}2{% elif d %}3{% else %}4{% endif %}");
    let [Node::If { branches, end }] = template.nodes.as_slice() else {
        panic!("expected one if");
    };
    assert_eq!(branches.len(), 4);
    let tests: Vec<_> = branches
        .iter()
        .map(|b| (b.test.as_ref().map(|t| t.path.text()), b.negated))
        .collect();
    assert_eq!(
        tests,
        [
            (Some("a".to_owned()), false),
            (Some("b.c".to_owned()), true),
            (Some("d".to_owned()), false),
            (None, false),
        ]
    );
    assert_eq!(end.column, 58);
    assert!(branches.iter().all(|b| b.nodes.len() == 1));
}

#[test]
fn for_has_an_optional_empty_branch_and_loop_fields() {
    let template = ok(
        "{% for line in order.lines %}{{ loop.index }}{{ line.name }}\
         {% if loop.first %}f{% endif %}{% if not loop.last %},{% endif %}\
         {% empty %}none{% endfor %}",
    );
    let [Node::For {
        var,
        iter,
        body,
        empty,
        ..
    }] = template.nodes.as_slice()
    else {
        panic!("expected one for");
    };
    assert_eq!(
        (var.as_str(), iter.path.text()),
        ("line", "order.lines".to_owned())
    );
    assert!(!iter.local);
    assert_eq!(body.len(), 4);
    assert!(matches!(&body[0], Node::Output(read) if read.local));
    assert!(matches!(&body[1], Node::Output(read) if read.local));
    let (_, nodes) = empty.as_ref().expect("an empty branch");
    assert_eq!(nodes, &[Node::Text("none".to_owned())]);
    let plain = ok("{% for a in l %}x{% endfor %}");
    assert!(matches!(&plain.nodes[0], Node::For { empty: None, .. }));
}

#[test]
fn the_innermost_loop_variable_wins_and_the_source_reads_the_outer_scope() {
    let template = ok(
        "{% for a in rows %}{% for a in a.children %}{{ a.name }}{% endfor %}{{ a }}{% endfor %}\
         {{ rows }}",
    );
    let [Node::For { iter, body, .. }, Node::Output(after)] = template.nodes.as_slice() else {
        panic!("expected a for and a value");
    };
    // The outer source names a given value, the inner one the outer loop's.
    assert!(!iter.local);
    let Node::For {
        iter: inner,
        body: inner_body,
        ..
    } = &body[0]
    else {
        panic!("expected a nested for");
    };
    assert!(inner.local);
    assert!(matches!(&inner_body[0], Node::Output(read) if read.local));
    assert!(matches!(&body[1], Node::Output(read) if read.local));
    assert!(!after.local);
}

#[test]
fn a_loop_variable_named_like_a_given_value_is_refused() {
    // `a` is read outside the loop (its source, and after it), so it is a
    // parameter; the loop variable may not take its name (design §4.4).
    assert_eq!(
        codes("{% for a in a %}{{ a }}{% endfor %}{{ a }}"),
        [Code::ShadowedName]
    );
}

#[test]
fn loop_is_only_defined_inside_a_for_and_has_three_fields() {
    assert_eq!(codes("{{ loop.index }}"), [Code::InvalidLoop]);
    assert_eq!(
        first_message("{{ loop.index }}"),
        "loop.index: loop is only defined inside {% for %}"
    );
    assert_eq!(
        first_message("{% for a in l %}{{ loop.frist }}{% endfor %}"),
        "{{ loop.frist }}: loop has the fields index (from 1), first and last; did you mean loop.first?"
    );
    for src in [
        "{% for a in l %}{{ loop }}{% endfor %}",
        "{% for a in l %}{{ loop.index.x }}{% endfor %}",
        "{% for a in l %}{% if loop.index %}x{% endif %}{% endfor %}",
        "{% for a in l %}{% for b in loop.first %}{% endfor %}{% endfor %}",
    ] {
        assert_eq!(codes(src), [Code::InvalidLoop], "{src}");
    }
}

#[test]
fn reserved_words_cannot_name_a_loop_variable_or_start_a_value() {
    for word in [
        "if",
        "elif",
        "else",
        "endif",
        "for",
        "in",
        "empty",
        "endfor",
        "use",
        "enduse",
        "section",
        "endsection",
        "not",
        "parent",
        "loop",
        "children",
        "true",
        "false",
    ] {
        let src = format!("{{% for {word} in l %}}{{% endfor %}}");
        assert_eq!(codes(&src), [Code::ReservedWord], "{src}");
    }
    assert_eq!(
        first_message("{% for loop in l %}{% endfor %}"),
        "{% for loop in l %}: loop is a reserved word; choose another name for the loop variable"
    );
    for src in [
        "{{ true }}",
        "{{ parent }}",
        "{{ use.x }}",
        "{% if section %}{% endif %}",
    ] {
        assert_eq!(codes(src), [Code::ReservedWord], "{src}");
    }
    // A field may be named like a reserved word; children is a value.
    ok("{{ a.if }}{{ a.loop }}{{ children }}");
    assert_eq!(codes("{{ children.x }}"), [Code::Syntax]);
    assert_eq!(codes("{% for c in children %}{% endfor %}"), [Code::Syntax]);
}

#[test]
fn paths_have_at_most_eight_segments_of_sixty_four_bytes() {
    let eight = ["a"; 8].join(".");
    ok(&format!("{{{{ {eight} }}}}"));
    assert_eq!(codes(&format!("{{{{ {eight}.a }}}}")), [Code::InvalidPath]);
    let name = "a".repeat(64);
    ok(&format!("{{{{ {name} }}}}"));
    assert_eq!(codes(&format!("{{{{ {name}a }}}}")), [Code::InvalidPath]);
    assert_eq!(
        codes(&format!("{{% for {name}a in l %}}{{% endfor %}}")),
        [Code::InvalidPath]
    );
}

#[test]
fn a_lone_brace_percent_or_hash_is_text() {
    let src = "{ } { x } {} {\"a\": 1} 50% #top }} %} #}";
    let template = ok(src);
    assert_eq!(template.nodes, [Node::Text(src.to_owned())]);
}

#[test]
fn a_tag_that_opens_and_does_not_parse_is_an_error_with_its_position() {
    let error = err("<p>\n  {{ name|upper }}</p>");
    assert_eq!(error.problems[0].at, at(2, 6));
    assert_eq!(
        error.to_string(),
        "t.html:2:6: {{ name|upper }}: only a name or a dotted path goes inside {{ }}; \
         format the value in Python"
    );
    assert_eq!(
        first_message("{% iff a %}"),
        "unknown tag {% iff a %}; did you mean {% if %}? Blocks are if and for; a component \
         name starts with an uppercase letter"
    );
    assert_eq!(codes("{% include \"card.html\" %}"), [Code::UnknownTag]);
    for src in [
        "{{ }}",
        "{{ a b }}",
        "{{ 'x' }}",
        "{{ a() }}",
        "{% %}",
        "{% if %}{% endif %}",
        "{% if a b %}{% endif %}",
        "{% if a == b %}{% endif %}",
        "{% if not %}{% endif %}",
        "{% else x %}",
        "{% for a of l %}{% endfor %}",
        "{% for a.b in l %}{% endfor %}",
    ] {
        assert!(
            matches!(codes(src).first(), Some(Code::Syntax | Code::UnknownTag)),
            "{src}: {:?}",
            codes(src)
        );
    }
}

#[test]
fn the_old_triple_braces_are_refused_with_the_new_spelling() {
    let error = err("{{{ body }}}");
    assert_eq!(error.problems[0].at, at(1, 1));
    assert_eq!(
        error.problems[0].message,
        "{{{ }}} is not needed: write {{ body }}; a block renders as html in text"
    );
}

#[test]
fn comments_are_removed_with_their_line_and_may_span_lines() {
    let template = ok("a\n  {# hidden #}  \nb{# one\ntwo #}c");
    assert_eq!(
        template.nodes,
        [
            Node::Text("a\n".to_owned()),
            Node::Text("b".to_owned()),
            Node::Text("c".to_owned())
        ]
    );
    let error = err("ok\n\n\n\n\n\n{# never closed");
    assert_eq!(error.problems[0].at, at(7, 1));
    assert_eq!(
        error.to_string(),
        "t.html:7:1: {# comment opened here is never closed; close it with #}"
    );
}

#[test]
fn standalone_block_lines_vanish_and_values_keep_theirs() {
    let template = ok("<ul>\n  {% for a in l %}\n  <li>{{ a }}</li>\n  {% endfor %}\n</ul>");
    let texts: Vec<String> = template
        .nodes
        .iter()
        .flat_map(|node| match node {
            Node::Text(text) => vec![text.clone()],
            Node::For { body, .. } => body
                .iter()
                .filter_map(|n| match n {
                    Node::Text(text) => Some(text.clone()),
                    _ => None,
                })
                .collect(),
            _ => Vec::new(),
        })
        .collect();
    assert_eq!(texts, ["<ul>\n", "  <li>", "</li>\n", "</ul>"]);
}

#[test]
fn unclosed_and_misplaced_blocks_name_what_is_open() {
    assert_eq!(
        err("a\n{% if x %}").to_string(),
        "t.html:2:4: {% if %} opened here is never closed; add {% endif %}"
    );
    assert_eq!(
        first_message("{% for a in l %}"),
        "{% for %} opened here is never closed; add {% endfor %}"
    );
    let error = err("{% if a %}\n\n\n{% endfor %}{% endif %}");
    assert_eq!(error.problems.len(), 1);
    assert_eq!(
        error.to_string(),
        "t.html:4:4: {% endfor %} closes nothing; the open block is {% if %} from line 1"
    );
    assert_eq!(
        first_message("{% endif %}"),
        "{% endif %} closes nothing; no block is open"
    );
    assert_eq!(
        first_message("{% if a %}{% else %}{% elif b %}{% endif %}"),
        "{% elif %} after {% else %}; the {% else %} branch comes last"
    );
    for src in [
        "{% if a %}{% else %}{% else %}{% endif %}",
        "{% for a in l %}{% else %}{% endfor %}",
        "{% for a in l %}{% empty %}{% empty %}{% endfor %}",
        "{% if a %}{% empty %}{% endif %}",
        "{% elif a %}",
        "{% empty %}",
    ] {
        assert_eq!(codes(src), [Code::UnexpectedTag], "{src}");
    }
}

#[test]
fn every_problem_is_reported_up_to_twenty() {
    let error = err("{{ a|b }}\n{% iff %}\n{{ true }}");
    let lines = error.lines();
    assert_eq!(lines.len(), 3);
    assert!(lines[0].starts_with("t.html:1:4: "));
    assert!(lines[1].starts_with("t.html:2:4: "));
    assert!(lines[2].starts_with("t.html:3:4: "));
    assert!(error.to_string().ends_with("(and 2 more problems)"));
    let many = "{{ a|b }}".repeat(25);
    let error = err(&many);
    assert_eq!(error.problems.len(), 20);
    assert!(error.truncated);
    assert!(error.to_string().ends_with("(and more problems)"));
}

#[test]
fn an_unclosed_opener_ends_reading_at_its_start() {
    for (src, message) in [
        ("x {{ a", "{{ opened here is never closed; close it with }}"),
        (
            "x {% if a",
            "{% opened here is never closed; close it with %}",
        ),
    ] {
        let error = err(src);
        assert_eq!(error.problems.len(), 1, "{src}");
        assert_eq!(error.problems[0].code, Code::UnclosedTag);
        assert_eq!(error.problems[0].at, at(1, 3));
        assert_eq!(error.problems[0].message, message);
    }
}

#[test]
fn nesting_is_limited_to_sixteen_blocks() {
    let nest = |depth: usize| {
        format!(
            "{}x{}",
            "{% if a %}".repeat(depth),
            "{% endif %}".repeat(depth)
        )
    };
    ok(&nest(16));
    assert_eq!(codes(&nest(17)), [Code::TooDeep]);
}

#[test]
fn a_template_holds_at_most_ten_thousand_nodes() {
    ok(&"{{ a }}".repeat(10_000));
    assert_eq!(codes(&"{{ a }}".repeat(10_001)), [Code::TooManyNodes]);
}

#[test]
fn size_and_nul_characters_are_limited() {
    assert_eq!(codes("a\0b"), [Code::ControlCharacter]);
    let big = "a".repeat(256 * 1024 + 1);
    assert_eq!(codes(&big), [Code::TooLarge]);
    ok(&"a".repeat(256 * 1024));
}

#[test]
fn every_code_has_a_distinct_id() {
    let mut ids: Vec<_> = Code::ALL.iter().map(|code| code.as_str()).collect();
    ids.sort_unstable();
    ids.dedup();
    assert_eq!(ids.len(), Code::ALL.len());
}

#[test]
fn if_and_elif_accept_is_none_and_is_not_none() {
    use hinoki_template::page::TestKind;

    let template = ok("{% if a is none %}1{% elif b.c is not none %}2{% else %}3{% endif %}");
    let [Node::If { branches, .. }] = template.nodes.as_slice() else {
        panic!("expected one if");
    };
    let summary: Vec<_> = branches
        .iter()
        .map(|b| (b.test.as_ref().map(|t| t.path.text()), b.negated, b.kind))
        .collect();
    assert_eq!(
        summary,
        [
            (Some("a".to_owned()), false, TestKind::IsNone),
            (Some("b.c".to_owned()), true, TestKind::IsNone),
            (None, false, TestKind::Truthy),
        ]
    );
    for bad in [
        "{% if a is true %}{% endif %}",
        "{% if a is not true %}{% endif %}",
        "{% if not a is none %}{% endif %}",
        "{% if is none %}{% endif %}",
    ] {
        assert_eq!(codes(bad), [Code::Syntax], "{bad}");
    }
}

#[test]
fn empty_sees_only_the_enclosing_scope() {
    assert!(
        codes("{% for x in xs %}{% empty %}{{ loop.index }}{% endfor %}")
            .contains(&Code::InvalidLoop)
    );
    assert!(codes("{% for x in xs %}{% empty %}{{ x }}{% endfor %}").contains(&Code::ShadowedName));
    ok("{% for x in xs %}{% for y in x.ys %}{% empty %}{{ loop.index }}{{ x }}{% endfor %}{% endfor %}");
}
