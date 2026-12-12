//! Component tags in page templates: `{% use X /%}`, `{% use X %}…{% enduse %}`,
//! sections and `{% use parent %}`; nested uses read one way only; components,
//! sections and `children` stay in text (design §4.2, §4.3, §9.3).

use hinoki_template::page::parser::{Attr, Body, Given};
use hinoki_template::page::usetag::Target;
use hinoki_template::page::{compile, Code, Node, PageError, Read};
use hinoki_template::Pos;

fn ok(src: &str) -> Vec<Node> {
    compile("p.html", src)
        .unwrap_or_else(|error| panic!("{src}: {error}"))
        .nodes
}

fn err(src: &str) -> PageError {
    match compile("p.html", src) {
        Ok(_) => panic!("{src}: compiled"),
        Err(error) => error,
    }
}

fn codes(src: &str) -> Vec<Code> {
    err(src).problems.iter().map(|issue| issue.code).collect()
}

fn first(src: &str) -> String {
    err(src).problems[0].message.clone()
}

fn the_use(nodes: &[Node]) -> (&Target, &[Attr], Option<&Body>) {
    match nodes {
        [Node::Use {
            target,
            attrs,
            body,
            ..
        }] => (target, attrs, body.as_ref()),
        _ => panic!("expected one use: {nodes:?}"),
    }
}

#[test]
fn a_bodiless_use_takes_literals_paths_numbers_booleans_and_bare_names() {
    let nodes = ok(
        "{% use Badge tone=\"ok\" label=order.status count=3 on=true off=false n=-2 \
                    title /%}",
    );
    let (target, attrs, body) = the_use(&nodes);
    assert_eq!(target, &Target::Name("Badge".to_owned()));
    assert!(body.is_none());
    let names: Vec<_> = attrs.iter().map(|a| a.name.as_str()).collect();
    assert_eq!(names, ["tone", "label", "count", "on", "off", "n", "title"]);
    assert_eq!(attrs[0].value, Given::Text("ok".to_owned()));
    assert!(
        matches!(&attrs[1].value, Given::Read(Read { path, local: false, .. }) if path.text() == "order.status")
    );
    assert_eq!(attrs[2].value, Given::Int(3));
    assert_eq!(attrs[3].value, Given::Bool(true));
    assert_eq!(attrs[4].value, Given::Bool(false));
    assert_eq!(attrs[5].value, Given::Int(-2));
    assert!(matches!(&attrs[6].value, Given::Read(Read { path, .. }) if path.text() == "title"));
}

#[test]
fn a_literal_may_hold_blanks_and_the_tag_closer() {
    let nodes = ok("{% use Button label=\"50%} off now\" /%}");
    let (_, attrs, _) = the_use(&nodes);
    assert_eq!(attrs[0].value, Given::Text("50%} off now".to_owned()));
    ok(&format!("{{% use B a=\"{}\" /%}}", "x".repeat(256)));
    assert_eq!(
        codes(&format!("{{% use B a=\"{}\" /%}}", "x".repeat(257))),
        [Code::Syntax]
    );
}

#[test]
fn a_body_holds_children_and_named_sections() {
    let nodes = ok("{% use Panel title=\"Actions\" %}<p>a</p>\
                    {% section footer %}<b>f</b>{% endsection %}<p>b</p>{% enduse %}");
    let (_, _, body) = the_use(&nodes);
    let body = body.expect("a body");
    assert_eq!(
        body.children,
        [
            Node::Text("<p>a</p>".to_owned()),
            Node::Text("<p>b</p>".to_owned())
        ]
    );
    assert_eq!(body.sections.len(), 1);
    assert_eq!(body.sections[0].name, "footer");
    assert_eq!(body.sections[0].after, 1);
    assert_eq!(body.sections[0].nodes, [Node::Text("<b>f</b>".to_owned())]);
}

#[test]
fn layouts_and_parent_overrides_read_as_the_design_writes_them() {
    let nodes = ok(
        "{% use Document title=page.title %}\n  <main id=\"main\">{{ content }}</main>\n  \
                    {% section footer %}<p>Support: help@example.com</p>{% endsection %}\n\
                    {% enduse %}\n",
    );
    assert!(matches!(the_use(&nodes).0, Target::Name(name) if name == "Document"));
    let nodes = ok(
        "{# themes/ledger/components/Document.html #}\n{% use parent %}\n{{ children }}\n\
                    {% section footer %}<footer class=\"lg-footer\">{{ site }}</footer>\
                    {% endsection %}\n{% enduse %}\n",
    );
    let (target, attrs, body) = the_use(&nodes);
    assert_eq!(target, &Target::Parent);
    assert!(attrs.is_empty());
    assert_eq!(body.expect("a body").sections[0].name, "footer");
    let nodes = ok("{% use shop.components.Badge /%}");
    assert!(matches!(the_use(&nodes).0, Target::Name(name) if name == "shop.components.Badge"));
}

#[test]
fn nested_uses_read_one_way_only() {
    let nodes = ok("{% use A %}{% use B /%}{% use C %}x{% enduse %}{% enduse %}");
    let (_, _, body) = the_use(&nodes);
    let children = &body.expect("a body").children;
    assert!(matches!(&children[0], Node::Use { body: None, .. }));
    assert!(matches!(&children[1], Node::Use { body: Some(_), .. }));
    // Without the marker the outer use has no enduse: reported at its tag
    // with both fixes, never matched by guessing.
    let error = err("{% use A %}{% use B %}x{% enduse %}");
    assert_eq!(error.problems.len(), 1);
    assert_eq!(error.problems[0].at, Some(Pos { line: 1, column: 4 }));
    assert_eq!(
        error.problems[0].message,
        "{% use A %} opened here is never closed; add {% enduse %}, or end the tag with /%} if \
         it has no body"
    );
    assert_eq!(
        first("{% use A /%}{% enduse %}"),
        "{% enduse %} closes nothing; no block is open"
    );
    assert_eq!(
        first("{% use A %}{% if a %}{% enduse %}{% endif %}{% enduse %}"),
        "{% enduse %} closes nothing; the open block is {% if %} from line 1"
    );
    assert_eq!(
        first("{% if a %}{% use A %}{% endif %}{% enduse %}"),
        "{% endif %} closes nothing; the open block is {% use A %} from line 1"
    );
}

#[test]
fn sections_sit_directly_in_a_use_body_once_each() {
    assert_eq!(
        first("{% section footer %}x{% endsection %}"),
        "{% section footer %} is outside any {% use %} body"
    );
    assert_eq!(
        codes("{% use P %}{% if a %}{% section f %}x{% endsection %}{% endif %}{% enduse %}"),
        [Code::UnexpectedTag]
    );
    assert_eq!(
        codes("{% use P %}{% section f %}a{% endsection %}{% section f %}b{% endsection %}{% enduse %}"),
        [Code::DuplicateName]
    );
    assert_eq!(
        codes("{% use P %}{% section children %}x{% endsection %}{% enduse %}"),
        [Code::ReservedWord]
    );
    for src in [
        "{% use P %}{% section Footer %}x{% endsection %}{% enduse %}",
        "{% use P %}{% section %}x{% endsection %}{% enduse %}",
        "{% use P %}{% section a b %}x{% endsection %}{% enduse %}",
    ] {
        assert_eq!(codes(src), [Code::Syntax], "{src}");
    }
    assert_eq!(codes("{% endsection %}"), [Code::UnexpectedTag]);
}

#[test]
fn use_tags_refuse_what_they_cannot_read() {
    assert_eq!(
        first("{% use Panel children=x %}{% enduse %}"),
        "{% use Panel children=x %}: children is the body between the tags; write it between \
         {% use %} and {% enduse %}"
    );
    assert_eq!(
        first("{% use B a=1 a=2 /%}"),
        "{% use B a=1 a=2 /%}: a is given twice"
    );
    for (src, code) in [
        ("{% use B if=1 /%}", Code::ReservedWord),
        ("{% use B loop /%}", Code::ReservedWord),
        ("{% use B a = b /%}", Code::Syntax),
        ("{% use B a='x' /%}", Code::Syntax),
        ("{% use B a=\"x /%}", Code::Syntax),
        ("{% use B a=x|upper /%}", Code::Syntax),
        ("{% use badge /%}", Code::Syntax),
        ("{% use Shop.Badge /%}", Code::Syntax),
        ("{% use %}", Code::Syntax),
        ("{% if a /%}{% endif %}", Code::Syntax),
        ("{% Badge /%}", Code::UnknownTag),
        ("{% use B a=99999999999999999999 /%}", Code::Syntax),
    ] {
        assert_eq!(codes(src), [code], "{src}");
    }
    assert_eq!(
        first("{% if a /%}{% endif %}"),
        "{% if a /%}: only {% use %} ends with /%}"
    );
    assert_eq!(
        first("{% Badge /%}"),
        "unknown tag {% Badge /%}; a component is used with {% use Badge %}"
    );
}

#[test]
fn components_and_sections_go_only_in_text() {
    let error = err("<a title=\"{% use Badge /%}\">x</a>");
    assert_eq!(
        error.to_string(),
        "p.html:1:14: {% use Badge /%} is refused inside a tag: components and sections go in \
         text, between tags"
    );
    for src in [
        "<a {% use Badge /%}>x</a>",
        "<a href=\"{% use Badge /%}\">x</a>",
        "<a href=\"/{% use parent %}x{% enduse %}\">x</a>",
        "<!-- {% use Badge /%} -->",
        "<textarea>{% use Badge /%}</textarea>",
        "{% use P %}<a {% section f %}x{% endsection %}>{% enduse %}",
    ] {
        let found = codes(src);
        assert!(
            found.contains(&Code::MisplacedComponent),
            "{src}: {found:?}"
        );
    }
}

#[test]
fn a_body_and_each_section_start_and_end_in_text() {
    let error = err("{% use P %}{% section f %}<b {% endsection %}>{% enduse %}");
    assert_eq!(error.problems[0].code, Code::BodyNotInText);
    assert_eq!(
        error.problems[0].message,
        "this {% section f %} ends in the <b> tag; it must end in text, where it started"
    );
    assert_eq!(
        codes("{% use P %}<a title=\"{% enduse %}\">"),
        [Code::BodyNotInText]
    );
    // The body is read apart from the html around the use.
    ok("<p>{% use P %}</p><p>{% enduse %}</p>");
    ok("<ul>{% for i in items %}{% if i.on %}{% use Row item=i /%}{% endif %}{% endfor %}</ul>");
}

#[test]
fn children_is_a_block_placed_only_in_text() {
    ok("<div>{{ children }}</div>{% if children %}x{% endif %}{% use P x=children /%}");
    for src in [
        "<a title=\"{{ children }}\">x</a>",
        "<a href=\"{{ children }}\">x</a>",
        "<!-- {{ children }} -->",
        "<title>{{ children }}</title>",
    ] {
        assert_eq!(codes(src), [Code::BlockNotInText], "{src}");
    }
    assert_eq!(
        first("<a title=\"{{ children }}\">x</a>"),
        "{{ children }} is refused inside the title attribute of <a>: children is a block of \
         html; it goes in text, between tags"
    );
    // A loop variable named like nothing reserved stays a value.
    ok("{% for item in l %}<a title=\"{{ item }}\">x</a>{% endfor %}");
}

#[test]
fn attributes_read_loop_variables_in_the_callers_scope() {
    let nodes = ok("{% for i in l %}{% use Row item=i n=loop.index all=l /%}{% endfor %}");
    let [Node::For { body, .. }] = nodes.as_slice() else {
        panic!("expected a for");
    };
    let (_, attrs, _) = the_use(body);
    let local: Vec<bool> = attrs
        .iter()
        .map(|attr| matches!(&attr.value, Given::Read(Read { local: true, .. })))
        .collect();
    assert_eq!(local, [true, true, false]);
}

#[test]
fn uses_and_sections_count_towards_the_nesting_limit() {
    let nest = |depth: usize| {
        format!(
            "{}x{}",
            "{% use A %}".repeat(depth),
            "{% enduse %}".repeat(depth)
        )
    };
    ok(&nest(16));
    assert_eq!(codes(&nest(17)), [Code::TooDeep]);
}

#[test]
fn standalone_component_lines_vanish() {
    let nodes = ok("<div>\n  {% use P %}\n  <p>x</p>\n  {% enduse %}\n</div>");
    assert_eq!(nodes[0], Node::Text("<div>\n".to_owned()));
    let (_, _, body) = the_use(&nodes[1..2]);
    assert_eq!(
        body.expect("a body").children,
        [Node::Text("  <p>x</p>\n".to_owned())]
    );
    assert_eq!(nodes[2], Node::Text("</div>".to_owned()));
}
