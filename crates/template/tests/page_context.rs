//! The html check of page templates: branches end where they start, block
//! tags sit only where every branch reads the same, values sit only where
//! escaping is enough, and address values are checked with their literal
//! text (design §9.3, §12).

use hinoki_template::context::{classify, Address};
use hinoki_template::lexer::{tokens, Dialect};
use hinoki_template::page::{compile, url_or_invalid, Code, Node, PageError, Read, Slot};
use hinoki_template::{Part, Pos};

fn compiled(src: &str) -> Vec<Node> {
    compile("c.html", src)
        .unwrap_or_else(|error| panic!("{src}: {error}"))
        .nodes
}

fn err(src: &str) -> PageError {
    match compile("c.html", src) {
        Ok(_) => panic!("{src}: compiled"),
        Err(error) => error,
    }
}

fn codes(src: &str) -> Vec<Code> {
    err(src).problems.iter().map(|issue| issue.code).collect()
}

/// The slots of the values, in source order, through every block.
fn slots(nodes: &[Node]) -> Vec<Slot> {
    let mut found = Vec::new();
    collect(nodes, &mut found);
    found
}

fn collect(nodes: &[Node], found: &mut Vec<Slot>) {
    for node in nodes {
        match node {
            Node::Output(Read { slot, .. }) => found.push(slot.clone().expect("a checked value")),
            Node::If { branches, .. } => branches.iter().for_each(|b| collect(&b.nodes, found)),
            Node::For { body, empty, .. } => {
                collect(body, found);
                if let Some((_, nodes)) = empty {
                    collect(nodes, found);
                }
            }
            _ => {}
        }
    }
}

fn addresses(src: &str) -> Vec<Address> {
    slots(&compiled(src))
        .into_iter()
        .filter_map(|slot| match slot {
            Slot::Url(address) => Some(address),
            _ => None,
        })
        .collect()
}

#[test]
fn the_two_payloads_that_broke_mail_are_refused() {
    for (src, at) in [
        (
            "<a {% if a %}title=\"{% endif %}{{ x }}\">go</a>",
            Pos {
                line: 1,
                column: 24,
            },
        ),
        (
            "{% for i in l %}<a title=\"{% endfor %}{{ x }}\">go</a>",
            Pos {
                line: 1,
                column: 30,
            },
        ),
    ] {
        let error = err(src);
        assert_eq!(error.problems[0].code, Code::SplitBranch, "{src}");
        assert_eq!(error.problems[0].at, Some(at), "{src}");
    }
    assert_eq!(
        err("<a {% if a %}title=\"{% endif %}{{ x }}\">go</a>").problems[0].message,
        "this {% if %} branch ends inside the title attribute of <a>, but the {% if %} started \
         in the <a> tag; each branch must end where it started"
    );
}

#[test]
fn branches_whose_html_diverges_are_refused() {
    for src in [
        // An attribute name chosen by a branch.
        "<a {% if a %}title{% else %}href{% endif %}=\"{{ x }}\">",
        // A quote opened in a loop body.
        "{% for i in l %}<a title=\"{{ i }}{% endfor %}\">",
        // A comment opened in an if.
        "{% if a %}<!--{% endif %}{{ x }}-->",
        // An elif branch that opens a value.
        "<a {% if a %}x{% elif b %}title=\"{% endif %}\">",
        // The empty branch of a loop opens a tag.
        "{% for i in l %}{% empty %}<b {% endfor %}>",
        // Branches that agree with each other but not with where the if
        // started: stricter than mail on purpose.
        "{% if a %}<p {% else %}<p {% endif %}>",
        // The body of a loop leaves a name that the next run would continue.
        "<a{% for i in l %} b{% endfor %}>",
    ] {
        let found = codes(src);
        assert!(
            matches!(found.first(), Some(Code::SplitBranch | Code::SplitName)),
            "{src}: {found:?}"
        );
    }
    // Text right after a block tag that ended a tag name continues it.
    assert_eq!(codes("<a{% if x %}{% endif %}b>"), [Code::SplitName]);
}

#[test]
fn branches_between_whole_attributes_and_inside_plain_values_are_accepted() {
    for src in [
        "<a{% if a %} hidden{% endif %}>x</a>",
        "<a href=\"{{ href }}\"{% if active %} aria-current=\"page\"{% endif %}>x</a>",
        "<a class=\"{% if a %}on{% else %}off{% endif %}\">x</a>",
        "<a class=\"btn{% if a %} a{% elif b %} b{% else %} c{% endif %}\">x</a>",
        "{% if a %}<b>{% else %}<i>{% endif %}x",
        "<ul>{% for i in l %}<li>{{ i }}</li>{% empty %}<li>none</li>{% endfor %}</ul>",
        "<!-- {% if a %}x{% endif %} -->",
        "{% for i in l %}<a href=\"{{ i.href }}\">{{ loop.index }}</a>{% endfor %}",
    ] {
        compiled(src);
    }
}

#[test]
fn block_tags_inside_an_address_are_refused_at_the_tag() {
    let error = err("<a href=\"{% for p in parts %}{{ p }}{% endfor %}\">x</a>");
    assert_eq!(error.problems[0].code, Code::MisplacedBlock);
    assert_eq!(
        error.to_string(),
        "c.html:1:13: {% for %} is refused inside the value of href: a block tag in an address \
         could build its scheme; build the address in Python"
    );
    for src in [
        "<a href=\"{% if a %}/x{% endif %}{{ u }}\">x</a>",
        "<a href=\"{{ a }}{% if x %}{% endif %}{{ b }}\">x</a>",
        "<q cite=\"{% if a %}x{% endif %}\">x</q>",
        "<a xlink:href=\"{% if a %}x{% endif %}\">x</a>",
        "<object data=\"{% if a %}x{% endif %}\"></object>",
        "<a onclick=\"{% if a %}x{% endif %}\">x</a>",
        "<a style=\"{% if a %}x{% endif %}\">x</a>",
        "<a ti{% if a %}x{% endif %}tle>x</a>",
        "<a title={% if a %}x{% endif %}>x</a>",
    ] {
        let found = codes(src);
        assert!(
            matches!(found.first(), Some(Code::MisplacedBlock | Code::SplitName)),
            "{src}: {found:?}"
        );
    }
}

#[test]
fn an_address_assembled_from_two_values_is_checked_whole() {
    let [first, second] = addresses("<a href=\"{{ a }}{{ b }}\">x</a>")
        .try_into()
        .expect("two address values");
    assert_eq!(url_or_invalid(&first, "javascript"), "about:invalid");
    assert_eq!(url_or_invalid(&second, ":alert(1)"), "about:invalid");
    assert_eq!(url_or_invalid(&first, "/x/"), "/x/");
    assert_eq!(url_or_invalid(&second, "y"), "y");
    assert_eq!(url_or_invalid(&first, "https://a"), "https://a");
}

#[test]
fn address_values_in_a_loop_are_each_checked_alone() {
    let [address] = addresses("{% for p in parts %}<a href=\"{{ p }}\">x</a>{% endfor %}")
        .try_into()
        .expect("one address value");
    assert_eq!(url_or_invalid(&address, "javascript"), "javascript");
    assert_eq!(url_or_invalid(&address, ":alert(1)"), "about:invalid");
    assert_eq!(
        url_or_invalid(&address, "javascript:alert(1)"),
        "about:invalid"
    );
}

#[test]
fn the_literal_text_around_an_address_value_counts() {
    let [after] = addresses("<a href=\"/u/{{ u }}\">x</a>")
        .try_into()
        .unwrap();
    assert_eq!(url_or_invalid(&after, "javascript:x"), "javascript:x");
    let [before] = addresses("<a href=\"{{ u }}:x\">x</a>").try_into().unwrap();
    assert_eq!(url_or_invalid(&before, "javascript"), "about:invalid");
    assert_eq!(url_or_invalid(&before, "/p"), "/p");
    // A character reference after the value could be a colon.
    let [reference] = addresses("<a href=\"{{ u }}&#58;alert(1)\">x</a>")
        .try_into()
        .unwrap();
    assert_eq!(url_or_invalid(&reference, "javascript"), "about:invalid");
    assert_eq!(url_or_invalid(&reference, "/p"), "/p");
}

#[test]
fn every_one_of_the_nineteen_address_attributes_is_checked() {
    for attr in [
        "href",
        "src",
        "action",
        "formaction",
        "background",
        "poster",
        "cite",
        "data",
        "xlink:href",
        "codebase",
        "longdesc",
        "usemap",
        "manifest",
        "icon",
        "lowsrc",
        "dynsrc",
        "archive",
        "classid",
        "profile",
    ] {
        let src = format!("<x {attr}=\"{{{{ u }}}}\">y</x>");
        let [address] = addresses(&src).try_into().expect(attr);
        assert_eq!(
            url_or_invalid(&address, "javascript:x"),
            "about:invalid",
            "{attr}"
        );
    }
}

#[test]
fn a_literal_prefix_with_another_scheme_or_a_reference_is_refused() {
    let error = err("<a href=\"javascript:{{ x }}\">x</a>");
    assert_eq!(error.problems[0].code, Code::UnsafeUrl);
    assert_eq!(
        error.problems[0].message,
        "{{ x }} is refused in href: the literal text before it gives a scheme that is not \
         http, https, mailto or tel"
    );
    assert_eq!(
        codes("<a href=\"java&#115;cript:{{ x }}\">x</a>"),
        [Code::UnsafeUrl]
    );
    assert!(err("<a href=\"java&#115;cript:{{ x }}\">x</a>").problems[0]
        .message
        .contains("character reference"));
    // cid: is mail's scheme; a page refuses it.
    assert_eq!(codes("<img src=\"cid:{{ x }}\">"), [Code::UnsafeUrl]);
    let mail = tokens("<img src=\"cid:{{ x }}\">", Dialect::Mail, Part::Html).unwrap();
    assert!(classify(mail).is_ok());
    for src in [
        "<a href=\"https://{{ host }}/p\">x</a>",
        "<a href=\"mailto:{{ who }}\">x</a>",
        "<a href=\"?q={{ q }}\">x</a>",
        "<a href=\"#{{ id }}\">x</a>",
    ] {
        compiled(src);
    }
}

#[test]
fn values_where_escaping_is_not_enough_are_refused() {
    for src in [
        "<a onclick=\"{{ x }}\">y</a>",
        "<a title={{ x }}>y</a>",
        "<{{ x }}>",
        "<a {{ x }}>y</a>",
        "<script>{{ x }}</script>",
        "<style>{{ x }}</style>",
    ] {
        assert_eq!(codes(src).first(), Some(&Code::UnsafeContext), "{src}");
    }
    assert_eq!(
        err("<a title={{ x }}>y</a>").to_string(),
        "c.html:1:13: {{ x }} is refused in the unquoted value of the title attribute of <a>: \
         escaping is not enough there"
    );
    for attr in [
        "style",
        "srcset",
        "imagesrcset",
        "srcdoc",
        "ping",
        "xml:base",
    ] {
        let src = format!("<x {attr}=\"{{{{ v }}}}\">y</x>");
        assert_eq!(codes(&src), [Code::ValueRefused], "{src}");
    }
}

#[test]
fn values_get_the_slot_of_where_they_sit() {
    let found = slots(&compiled(
        "<p title=\"{{ a }}\">{{ b }}<!-- {{ c }} --></p><a href=\"{{ d }}\">x</a>\
         <textarea>{{ e }}</textarea>",
    ));
    assert_eq!(found.len(), 5);
    assert_eq!(found[0], Slot::Escaped);
    assert_eq!(found[1], Slot::Text);
    assert_eq!(found[2], Slot::Escaped);
    assert!(matches!(found[3], Slot::Url(_)));
    assert_eq!(found[4], Slot::Escaped);
}

#[test]
fn a_template_ends_in_text() {
    for src in ["<a href=\"x\"", "<!-- x", "<p", "<a title=\"x"] {
        assert_eq!(codes(src), [Code::EndsOutsideText], "{src}");
    }
    assert_eq!(
        err("<p>\n<b").to_string(),
        "c.html:2:3: the template ends in the name of the <b> tag; it must end in text, after \
         its last tag"
    );
}

#[test]
fn one_compile_reports_every_misplaced_value_and_tag() {
    let error = err(
        "<a onclick=\"{{ a }}\">x</a>\n<a href=\"{% if b %}x{% endif %}\">y</a>\n\
         <a style=\"{{ c }}\">z</a>",
    );
    let found: Vec<_> = error.problems.iter().map(|p| (p.code, p.at)).collect();
    assert_eq!(
        found,
        [
            (
                Code::UnsafeContext,
                Some(Pos {
                    line: 1,
                    column: 16
                })
            ),
            (
                Code::MisplacedBlock,
                Some(Pos {
                    line: 2,
                    column: 13
                })
            ),
            (
                Code::ValueRefused,
                Some(Pos {
                    line: 3,
                    column: 14
                })
            ),
        ]
    );
}
