//! Call sites checked against the inferred parameters of the component they
//! use: unknown and missing parameters, unknown sections, `use parent`
//! forwarding everything, block-ness carried along every call edge, and the
//! size of the composed tree (design §4.3, §4.4, §9.4, §12).

use hinoki_template::page::{compile, Code, Composition, Library, PageError};

const LEVELS: [&str; 3] = ["theme ledger", "app templates", "built-in"];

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

/// Every problem as `code path:line:col: message`.
fn lines(components: &[(&str, usize, &str)]) -> Vec<String> {
    errors(components)
        .iter()
        .flat_map(|error| {
            error
                .problems
                .iter()
                .zip(error.lines())
                .map(|(issue, line)| format!("{} {line}", issue.code.as_str()))
        })
        .collect()
}

const PILL: &str = "<a href=\"{{ href }}\">{{ label }}</a>{% if count %}{{ count }}{% endif %}";

#[test]
fn an_unknown_parameter_is_refused_with_a_suggestion_and_the_parameters() {
    assert_eq!(
        lines(&[
            ("Pill", 2, PILL),
            ("Shell", 1, "<nav>{% use Pill hreff=h label=l /%}</nav>"),
        ]),
        [
            "unknown_parameter L1/Shell.html:1:9: {% use Pill /%}: Pill has no parameter hreff; \
             did you mean href? Its parameters are count (optional), href, label",
            "missing_parameter L1/Shell.html:1:9: {% use Pill /%}: Pill needs href (read outside \
             any {% if %} at L2/Pill.html:1:13)",
        ]
    );
}

#[test]
fn a_missing_required_parameter_names_where_it_is_read() {
    assert_eq!(
        lines(&[("Pill", 2, PILL), ("Shell", 1, "{% use Pill /%}")]),
        ["missing_parameter L1/Shell.html:1:4: {% use Pill /%}: Pill needs href and label (read \
          outside any {% if %} at L2/Pill.html:1:13 and 1:25)"]
    );
    // Optional parameters may be left out.
    composed(&[
        ("Pill", 2, PILL),
        ("Shell", 1, "{% use Pill href=h label=\"x\" /%}"),
    ]);
}

#[test]
fn a_section_the_component_does_not_read_is_refused() {
    let panel = "<div>{{ children }}{% if footer %}{{ footer }}{% endif %}</div>";
    assert_eq!(
        lines(&[
            ("Panel", 2, panel),
            (
                "Page",
                1,
                "{% use Panel %}x\n{% section footr %}y{% endsection %}{% enduse %}"
            ),
        ]),
        ["unknown_section L1/Page.html:2:4: {% section footr %}: Panel has no section footr; did \
          you mean footer? Its parameters are children, footer (optional)"]
    );
}

#[test]
fn a_body_is_children_only_when_it_holds_more_than_blanks() {
    let badge = "<b>{{ label }}</b>";
    assert_eq!(
        lines(&[
            ("Badge", 2, badge),
            ("Page", 1, "{% use Badge label=l %}hello{% enduse %}"),
        ]),
        [
            "unknown_section L1/Page.html:1:4: {% use Badge %}: Badge does not place children; \
          Its parameters are label"
        ]
    );
    let panel = "<div>{% if children %}{{ children }}{% endif %}{{ footer }}</div>";
    composed(&[
        ("Panel", 2, panel),
        (
            "Page",
            1,
            "{% use Panel %}\n  {% section footer %}y{% endsection %}\n{% enduse %}",
        ),
    ]);
}

#[test]
fn a_value_and_a_section_of_the_same_name_are_refused() {
    // File-local, so refused when the template compiles.
    let src = "{% use Panel footer=x %}{% section footer %}y{% endsection %}{% enduse %}";
    let error = compile("p.html", src).expect_err("a value and a section named alike");
    assert_eq!(
        error.lines(),
        ["p.html:1:4: {% use Panel %}: footer is given twice, as a value and as a section"]
    );
    assert_eq!(error.problems[0].code, Code::DuplicateName);
}

#[test]
fn use_parent_forwards_every_parameter_of_the_parent_not_only_those_it_places() {
    let composition = composed(&[
        (
            "Doc",
            2,
            "{% if scripts %}{{ scripts }}{% endif %}{% for s in styles %}<i>{{ s }}</i>\
             {% endfor %}{{ children }}",
        ),
        (
            "Doc",
            0,
            "{% use parent %}<main>{{ children }}</main>{% enduse %}",
        ),
    ]);
    let call = composition
        .calls
        .iter()
        .find(|call| call.caller == ("Doc".to_owned(), 0))
        .expect("the use parent call");
    assert_eq!(call.forwarded, ["scripts", "styles"]);
}

#[test]
fn an_override_takes_the_parameters_of_the_version_below() {
    let parent = "{% for s in styles %}<i>{{ s }}</i>{% endfor %}\
                  {% if note %}<p>{{ note }}</p>{% endif %}";
    let components = [("Doc", 2, parent), ("Doc", 0, "{% use parent /%}")];
    // A parent-only name may be given, and an optional one left out.
    composed(&[
        components[0],
        components[1],
        ("Page", 1, "{% use Doc styles=s /%}"),
    ]);
    assert_eq!(
        lines(&[components[0], components[1], ("Page", 1, "{% use Doc /%}")]),
        // A loop source is read at its {% for %} tag.
        [
            "missing_parameter L1/Page.html:1:4: {% use Doc /%}: Doc needs styles (read outside \
          any {% if %} at L2/Doc.html:1:4)"
        ]
    );
    // Under a guard on the name, use parent makes it optional.
    composed(&[
        components[0],
        ("Doc", 0, "{% if styles %}{% use parent /%}{% endif %}"),
        ("Page", 1, "{% use Doc /%}"),
    ]);
}

#[test]
fn the_composition_lists_what_every_component_takes() {
    let parent = "{% for s in styles %}<i>{{ s }}</i>{% endfor %}\
                  {% if note %}<p>{{ note }}</p>{% endif %}";
    let takes = |own: &str| {
        let composition = composed(&[("Doc", 2, parent), ("Doc", 0, own)]);
        let pairs = |key: (&str, usize)| -> Vec<(String, bool)> {
            composition.takes[&(key.0.to_owned(), key.1)]
                .iter()
                .map(|(name, required)| (name.clone(), *required))
                .collect()
        };
        (pairs(("Doc", 0)), pairs(("Doc", 2)))
    };
    let below = vec![("note".to_owned(), false), ("styles".to_owned(), true)];
    // use parent forwards what the version below takes, required as there.
    assert_eq!(
        takes("<h1>{{ title }}</h1>{% use parent /%}"),
        (
            vec![
                ("note".to_owned(), false),
                ("styles".to_owned(), true),
                ("title".to_owned(), true),
            ],
            below.clone(),
        )
    );
    // Under a guard on the name, the forwarded name is optional.
    assert_eq!(
        takes("{% if styles %}{% use parent /%}{% endif %}"),
        (
            vec![("note".to_owned(), false), ("styles".to_owned(), false)],
            below,
        )
    );
}

#[test]
fn use_parent_may_not_give_the_parent_an_unknown_parameter() {
    assert_eq!(
        lines(&[
            ("Doc", 2, "<p>{{ title }}</p>"),
            ("Doc", 0, "{% use parent titel=t /%}"),
        ]),
        ["unknown_parameter L0/Doc.html:1:4: {% use parent /%}: Doc has no parameter titel; did \
          you mean title? Its parameters are title"]
    );
}

#[test]
fn children_given_to_a_value_placed_in_an_attribute_is_refused_at_the_call() {
    assert_eq!(
        lines(&[
            ("Pill", 2, PILL),
            (
                "Card",
                1,
                "<div>{% use Pill href=children label=\"x\" /%}{{ children }}</div>"
            ),
        ]),
        [
            "block_not_in_text L1/Card.html:1:9: {% use Pill /%}: children is a block (html), but \
          Pill places href outside text (L2/Pill.html:1:13)"
        ]
    );
}

#[test]
fn a_section_given_to_a_value_placed_in_an_attribute_is_refused() {
    assert_eq!(
        lines(&[
            ("Tip", 2, "<a title=\"{{ tip }}\">x</a>"),
            (
                "Page",
                1,
                "{% use Tip %}\n{% section tip %}<b>y</b>{% endsection %}\n{% enduse %}"
            ),
        ]),
        ["block_not_in_text L1/Page.html:2:4: {% section tip %}: tip is a block (html), but Tip \
          places it outside text (L2/Tip.html:1:14)"]
    );
}

#[test]
fn a_block_forwarded_through_three_call_levels_into_an_attribute_is_refused() {
    let found = lines(&[
        (
            "A",
            1,
            "{% use B %}{% section x %}<b>y</b>{% endsection %}{% enduse %}",
        ),
        ("B", 1, "<div>{% use C y=x /%}</div>"),
        ("C", 1, "<p>{% use D z=y /%}</p>"),
        ("D", 1, "<a title=\"{{ z }}\">x</a>"),
    ]);
    assert_eq!(
        found,
        [
            "block_not_in_text L1/A.html:1:15: {% section x %}: x is a block (html), but B places \
          it outside text (L1/D.html:1:14, through B.x -> C.y -> D.z)"
        ]
    );
}

#[test]
fn a_block_forwarded_by_use_parent_into_an_attribute_is_refused() {
    let found = lines(&[
        ("Tip", 2, "<a title=\"{{ tip }}\">x</a>"),
        ("Tip", 0, "{% use parent /%}"),
        (
            "Page",
            1,
            "{% use Tip %}{% section tip %}<b>y</b>{% endsection %}{% enduse %}",
        ),
    ]);
    assert_eq!(
        found,
        ["block_not_in_text L1/Page.html:1:17: {% section tip %}: tip is a block (html), but Tip \
          places it outside text (L2/Tip.html:1:14, through Tip.tip -> Tip.tip (use parent))"]
    );
}

#[test]
fn a_block_placed_in_text_through_forwarding_is_accepted() {
    composed(&[
        (
            "A",
            1,
            "{% use B %}{% section x %}<b>y</b>{% endsection %}{% enduse %}",
        ),
        ("B", 1, "<div>{% use C y=x /%}</div>"),
        ("C", 1, "<p>{{ y }}</p>"),
    ]);
}

#[test]
fn the_composed_tree_holds_at_most_one_hundred_thousand_nodes() {
    // K holds 9,999 nodes; ten uses of it and the page's own ten uses make
    // 100,000 nodes, one text node more is over.
    let k = "{{ a }}".repeat(9_999);
    let page = "{% use K a=v /%}".repeat(10);
    let composition = composed(&[("K", 1, &k), ("Page", 1, &page)]);
    assert_eq!(composition.sizes[&("Page".to_owned(), 1)], 100_000);
    let over = format!("{page}x");
    let found = errors(&[("K", 1, &k), ("Page", 1, &over)]);
    assert_eq!(found.len(), 1);
    assert_eq!(found[0].template, "L1/Page.html");
    let issue = &found[0].problems[0];
    assert_eq!(issue.code, Code::TooManyComposedNodes);
    assert_eq!(
        issue.message,
        "the page Page is composed of more than 100000 nodes, each component's template counted \
         once per use: K (9999 nodes) is used 10 times"
    );
}

#[test]
fn use_parent_with_a_body_of_blanks_and_sections_forwards_children() {
    let composition = composed(&[
        ("Doc", 2, "<main>{{ children }}</main>{{ footer }}"),
        (
            "Doc",
            0,
            "{% use parent %}\n{% section footer %}<p>x</p>{% endsection %}\n{% enduse %}",
        ),
    ]);
    let call = composition
        .calls
        .iter()
        .find(|call| call.caller == ("Doc".to_owned(), 0))
        .expect("the use parent call");
    // Blanks are no children: the override's own children go to the parent.
    assert_eq!(call.forwarded, ["children"]);
}
