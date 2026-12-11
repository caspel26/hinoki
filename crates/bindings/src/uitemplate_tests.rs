//! Placements a component template may and may not hold, and the URL check.

use super::*;

fn kinds(source: &str) -> Vec<(String, &'static str)> {
    compile(source)
        .unwrap_or_else(|refusal| panic!("{source}: refused: {}", refusal.reason))
        .iter()
        .filter_map(Piece::kind)
        .map(|(name, kind)| (name.to_owned(), kind))
        .collect()
}

fn refused(source: &str) -> Refusal {
    match compile(source) {
        Ok(_) => panic!("{source}: accepted"),
        Err(refusal) => refusal,
    }
}

fn assert_refused(sources: &[&str]) {
    for source in sources {
        refused(source);
    }
}

fn text(name: &str) -> (String, &'static str) {
    (name.to_owned(), "text")
}

fn url(name: &str) -> (String, &'static str) {
    (name.to_owned(), "url")
}

/// Renders `source` with every value set to `value`, the Python way.
fn rendered(source: &str, value: &str) -> (String, Vec<String>) {
    let mut out = String::new();
    let mut replaced = Vec::new();
    for piece in compile(source).unwrap() {
        match piece {
            Piece::Literal(text) => out.push_str(&text),
            Piece::Text(_) => write_escaped(&mut out, value),
            Piece::Slot(_) => out.push_str(value),
            Piece::Url {
                name,
                checked,
                suffix,
            } => {
                if !push_url(&mut out, value, checked, &suffix) {
                    replaced.push(name);
                }
            }
        }
    }
    (out, replaced)
}

#[test]
fn text_comments_and_quoted_attributes_are_escaped_slots() {
    assert_eq!(
        kinds("<p class=\"{{ a }}\" title='{{ b }}'>{{ c }}<!-- {{ d }} --></p>"),
        vec![text("a"), text("b"), text("c"), text("d")]
    );
    assert_eq!(
        kinds("<div>{{{ body }}}</div>"),
        vec![("body".to_owned(), "slot")]
    );
}

#[test]
fn url_attributes_are_marked_whatever_their_case() {
    assert_eq!(
        kinds("<A HREF=\"{{ u }}\">x</A><img src='{{ s }}' alt=\"\"><svg><a xlink:href=\"{{ x }}\"></a></svg>"),
        vec![url("u"), url("s"), url("x")]
    );
    for attribute in ["cite", "data", "poster", "action", "background"] {
        assert_eq!(
            kinds(&format!("<x {attribute}=\"{{{{ u }}}}\"></x>")),
            vec![url("u")]
        );
    }
}

#[test]
fn every_unsafe_value_placement_is_refused() {
    assert_refused(&[
        "<a href={{ u }}>",
        "<a title=x{{ u }}>",
        "<a title= {{ u }}>",
        "<{{ t }}>",
        "<a {{ attr }}>",
        "<a {{ attr }}=\"x\">",
        "</a {{ x }}>",
        "<a{{ x }}>",
        "<div onclick=\"{{ x }}\"></div>",
        "<div ONMOUSEOVER='{{ x }}'></div>",
        "<p style=\"{{ x }}\"></p>",
        "<img srcset=\"{{ x }}\">",
        "<img src=\"/a.png\" SRCSET=\"{{ x }}\">",
        "<a ping=\"{{ x }}\">",
        "<svg xml:base=\"{{ x }}\"></svg>",
        "<?x {{ y }}>",
        "</ {{ y }}>",
        "<a title=\"x\"{{ y }}>",
    ]);
}

#[test]
fn elements_a_browser_reads_differently_are_refused() {
    assert_refused(&[
        "<script>x</script>",
        "<SCRIPT src=\"/a.js\"></SCRIPT>",
        "<style>p{}</style>",
        "<link rel=stylesheet href=/x.css>",
        "<meta http-equiv=refresh content=\"{{ x }}\">",
        "<base href=\"{{ x }}\">",
        "<iframe srcdoc=\"{{ x }}\"></iframe>",
        "<object data=\"{{ x }}\"></object>",
        "<embed src=\"/x\">",
        "<form method=post></form>",
        "<textarea>{{ x }}</textarea>",
        "<title>{{ x }}</title>",
        "<xmp></xmp>",
        "<noscript></noscript>",
        "<noembed></noembed>",
        "<noframes></noframes>",
        "<plaintext>",
        "<svg><title>t</title></svg>",
        "<svg><animate attributeName=\"href\" values=\"{{ x }}\"/></svg>",
        "<svg><set attributeName=\"href\" to=\"javascript:alert(1)\"/></svg>",
        "<svg><animateMotion/></svg>",
    ]);
}

#[test]
fn the_shapes_that_mislead_the_mail_scanner_stay_refused() {
    // A misnamed raw-text end tag, raw-text elements, CDATA in foreign
    // content and a comment that a browser ends later than at its first `>`.
    assert_refused(&[
        "<script>x</scriptx><a title='{{ x }}'>",
        "<xmp><a title=\"</xmp><b {{ x }}\">",
        "<svg><style><a title=\"</style><b {{ x }}\">",
        "<math><![CDATA[ > <a title=\"]]><b {{ x }}\">",
        "<!-- > <a title=\"--><b {{ x }}\">",
    ]);
    for suffix in [":alert(1)", "\t:alert(1)"] {
        let source = format!("<a href=\"{{{{ u }}}}{suffix}\">");
        let (html, replaced) = rendered(&source, "javascript");
        assert!(html.starts_with("<a href=\"about:invalid"), "{source}");
        assert_eq!(replaced, vec!["u".to_owned()]);
    }
    refused("<a href=\"{{ u }}&#58;alert(1)\">");
}

#[test]
fn literal_script_and_style_attributes_are_refused() {
    assert_refused(&[
        "<div onclick=\"go()\"></div>",
        "<div OnClick=go()></div>",
        "<p style=\"color:red\"></p>",
        "<p/style=\"color:red\"></p>",
        "<img/src=\"/x\"/onerror=\"alert(1)\">",
        "<a href=\"/x\"/onclick=\"x\">",
        "</p onclick=\"x\">",
        "<x srcdoc=\"<p>\"></x>",
    ]);
}

#[test]
fn declarations_and_cdata_are_refused_but_comments_are_read_to_their_end() {
    assert_refused(&[
        "<!DOCTYPE html>",
        "<svg><![CDATA[ > ]]></svg>",
        "<svg><![CDATA[ > <a title=\"]]><p {{ x }}\">]]></svg>",
        "<!x>",
    ]);
    // A `>` inside a comment does not end it, so the tag after is not a tag.
    assert_eq!(kinds("<!-- a > <p {{ x }} -->"), vec![text("x")]);
    assert_eq!(kinds("<!-- a -- > b --!>{{ x }}"), vec![text("x")]);
    assert_eq!(
        kinds("<!-->{{ x }}<!--->{{ y }}"),
        vec![text("x"), text("y")]
    );
    // After the comment, the scanner is back in text.
    refused("<!-- x --><a {{ y }}>");
    refused("<!-- x --><script></script>");
}

#[test]
fn end_tags_are_read_like_start_tags() {
    // A quoted `>` in an end tag's attribute does not end the tag.
    assert_eq!(kinds("</a title=\"x>y\">{{ x }}"), vec![text("x")]);
    refused("</a title=\">\" {{ y }}>");
    assert_eq!(kinds("</>{{ x }}"), vec![text("x")]);
}

#[test]
fn a_template_must_end_in_text() {
    assert_refused(&[
        "<p class=\"x",
        "<p class=x",
        "<p",
        "<!-- open",
        "<a href=\"{{ u }}\"",
    ]);
    kinds("<p>open element</p><b>");
}

#[test]
fn slots_stand_only_in_text() {
    assert_refused(&[
        "<a title=\"{{{ body }}}\">",
        "<a {{{ body }}}>",
        "<!-- {{{ body }}} -->",
        "<a href=\"{{{ body }}}\">",
    ]);
}

#[test]
fn a_lone_less_than_sign_is_text() {
    // `< ` and `<1` are text for a browser too.
    assert_eq!(kinds("a < {{ x }} <1 {{ y }}"), vec![text("x"), text("y")]);
    refused("a <{{ x }}");
}

#[test]
fn stray_braces_are_refused() {
    let refusal = refused("<p>{{ user.name }}</p>");
    assert_eq!(refusal.at, 3);
    refused("<p>{{</p>");
    kinds("<p>{ } }} {x}</p>");
}

#[test]
fn url_values_built_from_pieces_need_a_fixed_start() {
    assert_refused(&[
        "<a href=\"{{ a }}{{ b }}\">",
        "<a href=\"{{ a }}/{{ b }}\">",
        "<a href=\"java{{ a }}\">",
        "<a href=\" {{ a }}\">",
        "<a href=\"javascript&colon;{{ a }}\">",
        "<a href=\"&#47;{{ a }}\">",
        "<a href=\"h\nttps://{{ a }}\">",
    ]);
    for start in ["/u/", "?q=", "#", "http://", "HTTPS://", "mailto:", "tel:"] {
        let source = format!("<a href=\"{start}{{{{ a }}}}/{{{{ b }}}}\">");
        assert_eq!(kinds(&source), vec![url("a"), url("b")], "{source}");
    }
}

#[test]
fn a_value_that_starts_a_url_is_checked_with_the_rest_of_the_attribute() {
    let link = "<a href=\"{{ u }}\">x</a>";
    for bad in [
        "javascript:alert(1)",
        " JaVaScRiPt:x",
        "java\tscript:x",
        "java\nscript:x",
        "data:text/html,x",
        "vbscript:x",
        "\u{0}javascript:x",
    ] {
        let (html, replaced) = rendered(link, bad);
        assert_eq!(html, "<a href=\"about:invalid\">x</a>", "{bad:?}");
        assert_eq!(replaced, vec!["u".to_owned()]);
    }
    for good in [
        "/users/1",
        "https://e.x",
        "mailto:a@b",
        "?q=a:b",
        "#top",
        "rel/a:b",
    ] {
        let (html, replaced) = rendered(link, good);
        assert!(replaced.is_empty(), "{good}");
        assert!(html.contains("href=\""), "{good}");
    }
    // The literal rest of the attribute is checked with the value.
    let (html, replaced) = rendered("<a href=\"{{ u }}:alert(1)\">", "javascript");
    assert_eq!(html, "<a href=\"about:invalid:alert(1)\">");
    assert_eq!(replaced, vec!["u".to_owned()]);
    let (_, replaced) = rendered("<a href=\"{{ u }}/edit\">", "/users/1");
    assert!(replaced.is_empty());
}

#[test]
fn values_after_a_fixed_start_and_in_text_are_only_escaped() {
    let (html, replaced) = rendered("<a href=\"/u/{{ id }}\">", "\"><script>");
    assert_eq!(html, "<a href=\"/u/&quot;&gt;&lt;script&gt;\">");
    assert!(replaced.is_empty());
    let (html, _) = rendered("<p>{{ x }}</p>", "<img src=x onerror=alert(1)>");
    assert_eq!(html, "<p>&lt;img src=x onerror=alert(1)&gt;</p>");
    let (html, _) = rendered("<!-- {{ x }} -->", "-->");
    assert_eq!(html, "<!-- --&gt; -->");
    let (html, replaced) = rendered("<svg><a xlink:href=\"{{ u }}\"></a></svg>", "javascript:x");
    assert_eq!(html, "<svg><a xlink:href=\"about:invalid\"></a></svg>");
    assert_eq!(replaced, vec!["u".to_owned()]);
}

#[test]
fn positions_are_lines_and_columns_in_characters() {
    let source = "<p>\n  é<b onclick=\"x\">";
    let refusal = refused(source);
    assert_eq!(refusal.name, "onclick");
    let (line, column) = line_column(source, refusal.at);
    assert_eq!(line, 2);
    assert!(column > 3, "{column}");
    assert_eq!(line_column("ab\ncd", 4), (2, 2));
    assert_eq!(line_column("", 0), (1, 1));
}

#[test]
fn a_template_has_a_size_limit() {
    let big = "a".repeat(MAX_SOURCE_BYTES + 1);
    assert!(refused(&big).reason.contains("at most"));
    kinds(&"a".repeat(MAX_SOURCE_BYTES));
}

#[test]
fn spacing_around_equals_and_entities_in_values_do_not_hide_a_url() {
    assert_eq!(kinds("<a href = \"{{ u }}\">x</a>"), vec![url("u")]);
    assert_eq!(kinds("<a\nHREF\t=\n'{{ u }}'>x</a>"), vec![url("u")]);
    // An entity in a value is escaped, so the browser never decodes it.
    // The browser reads `jav&#x61;script:x` literally: `&` and `#` are not
    // scheme characters, so it is a relative address.
    let (html, replaced) = rendered("<a href=\"{{ u }}\">", "jav&#x61;script:x");
    assert_eq!(html, "<a href=\"jav&amp;#x61;script:x\">");
    assert!(replaced.is_empty());
    let (html, replaced) = rendered("<a href=\"{{ u }}\">", "javascript&colon;x");
    assert_eq!(html, "<a href=\"javascript&amp;colon;x\">");
    assert!(replaced.is_empty());
}

#[test]
fn a_slash_after_a_blank_does_not_hide_the_next_attribute() {
    // A browser reads that `/` as a self-closing slash: `href` is an attribute.
    for source in [
        "<a x /href=\"{{ u }}\">x</a>",
        "<a x\t/href=\"{{ u }}\">x</a>",
    ] {
        assert_eq!(kinds(source), vec![url("u")], "{source}");
        let (html, replaced) = rendered(source, "javascript:alert(1)");
        assert!(html.contains("href=\"about:invalid\""), "{html}");
        assert_eq!(replaced, vec!["u".to_owned()]);
    }
    assert_refused(&[
        "<a x /onclick=\"go()\">",
        "<a x /style=\"color:red\">",
        "<a x /srcdoc=\"<p>\">",
        "<img x /srcset=\"{{ u }}\">",
        "<a x /{{ u }}>",
    ]);
}

#[test]
fn a_character_reference_after_a_checked_url_value_is_refused_before_a_path() {
    // The browser decodes these in an attribute: `javascript` followed by
    // `&#58;` would be `javascript:`.
    for reference in ["&#58;", "&#x3A;", "&colon;", "&Tab;", "&NewLine;", "&amp;"] {
        let source = format!("<a href=\"{{{{ u }}}}{reference}alert(1)\">x</a>");
        let refusal = refused(&source);
        assert_eq!(refusal.name, "u", "{source}");
        assert!(refusal.reason.contains("character reference"), "{source}");
    }
    refused("<a href=\"{{ u }}x&#58;\">x</a>");
    // After a literal `/`, `?` or `#` no reference can reach the scheme.
    for source in [
        "<a href=\"{{ u }}?a=1&amp;b=2\">x</a>",
        "<a href=\"{{ u }}/x&#58;y\">x</a>",
        "<a href=\"{{ u }}#a&amp;b\">x</a>",
    ] {
        assert_eq!(kinds(source), vec![url("u")], "{source}");
    }
    let (html, replaced) = rendered("<a href=\"{{ u }}?a&amp;b\">", "javascript:x");
    assert_eq!(html, "<a href=\"about:invalid?a&amp;b\">");
    assert_eq!(replaced, vec!["u".to_owned()]);
}

#[test]
fn a_character_reference_never_makes_a_fixed_start() {
    assert_refused(&[
        "<a href=\"&#47;{{ a }}\">",
        "<a href=\"&sol;{{ a }}\">",
        "<a href=\"&quest;{{ a }}\">",
        "<a href=\"&num;{{ a }}\">",
        "<a href=\"http&colon;//{{ a }}\">",
        "<a href=\"http&#58;//{{ a }}\">",
        "<a href=\"&#106;avascript:{{ a }}\">",
        "<a href=\"java&Tab;script:{{ a }}\">",
        "<a href=\"java&NewLine;script:{{ a }}\">",
    ]);
}

#[test]
fn attributes_that_submit_a_form_are_refused() {
    // A button in a component could otherwise submit a form of the page.
    for attribute in [
        "form",
        "formaction",
        "FormMethod",
        "formenctype",
        "formtarget",
        "formnovalidate",
    ] {
        let refusal = refused(&format!("<button {attribute}=\"x\">go</button>"));
        assert_eq!(refusal.name, attribute.to_ascii_lowercase());
        assert!(refusal.reason.contains("read-only"), "{}", refusal.reason);
    }
    refused("<button formaction=\"{{ u }}\">go</button>");
    kinds("<button type=\"button\" formatted=\"x\">go</button>");
}
