//! Parameter inference of template-only components (design §4.4, §12):
//! what counts as a read, guarded and unguarded reads, and loop variables
//! that take the name of a parameter.

use hinoki_template::page::{compile, Code, PageError, PageTemplate};
use hinoki_template::Pos;

fn ok(src: &str) -> PageTemplate {
    compile("C.html", src).unwrap_or_else(|error| panic!("{src}: {error}"))
}

fn err(src: &str) -> PageError {
    match compile("C.html", src) {
        Ok(_) => panic!("{src}: compiled"),
        Err(error) => error,
    }
}

/// The parameters of `src` as `name` or `name?` (optional), in name order.
fn params(src: &str) -> Vec<String> {
    ok(src)
        .inferred
        .params
        .iter()
        .map(|(name, param)| match param.required {
            true => name.clone(),
            false => format!("{name}?"),
        })
        .collect()
}

#[test]
fn a_read_outside_a_guard_is_required_and_a_guarded_one_optional() {
    assert_eq!(params("{{ a }}{% if b %}{{ b }}{% endif %}"), ["a", "b?"]);
}

#[test]
fn a_test_on_a_path_guards_its_first_name() {
    assert_eq!(
        params("{% if user.name %}<b>{{ user.name }}</b>{% endif %}"),
        ["user?"]
    );
}

#[test]
fn a_guard_covers_loops_and_nested_blocks_in_its_branch() {
    assert_eq!(
        params(
            "{% if items %}<ul>{% for i in items %}<li>{% if i.x %}{{ items }}{% endif %}</li>\
             {% endfor %}</ul>{% endif %}"
        ),
        ["items?"]
    );
}

#[test]
fn the_else_of_if_not_is_guarded_and_the_else_of_if_is_not() {
    assert_eq!(
        params("{% if not note %}none{% else %}{{ note }}{% endif %}"),
        ["note?"]
    );
    assert_eq!(
        params("{% if note %}x{% else %}{{ note }}{% endif %}"),
        ["note"]
    );
}

#[test]
fn every_branch_after_if_not_is_guarded_and_an_elif_guards_its_own_name() {
    assert_eq!(
        params("{% if not p %}a{% elif q %}{{ p }}{% endif %}"),
        ["p?", "q?"]
    );
    assert_eq!(
        params("{% if a %}x{% elif p %}{{ p }}{% endif %}"),
        ["a?", "p?"]
    );
    // After a plain `if p`, an `elif` runs when p is false.
    assert_eq!(
        params("{% if p %}x{% elif q %}{{ p }}{% endif %}"),
        ["p", "q?"]
    );
}

#[test]
fn a_default_in_the_else_branch_keeps_the_parameter_optional() {
    assert_eq!(
        params("{% if note %}{{ note }}{% else %}No note{% endif %}"),
        ["note?"]
    );
}

#[test]
fn a_name_only_tested_is_optional() {
    assert_eq!(params("{% if flag %}y{% endif %}"), ["flag?"]);
    assert_eq!(params("{% if not flag %}y{% endif %}"), ["flag?"]);
}

#[test]
fn a_loop_source_and_reads_in_an_unguarded_loop_body_are_required() {
    assert_eq!(
        params("{% for i in items %}{{ x }}{{ i.name }}{{ loop.index }}{% endfor %}"),
        ["items", "x"]
    );
}

#[test]
fn forwarded_values_are_reads() {
    assert_eq!(params("{% use X a=p.b /%}"), ["p"]);
    assert_eq!(params("{% use X q /%}"), ["q"]);
    assert_eq!(params("{% if q %}{% use X q /%}{% endif %}"), ["q?"]);
    // Literals are no reads.
    assert_eq!(
        params("{% use X a=\"t\" b=1 c=true /%}"),
        Vec::<String>::new()
    );
}

#[test]
fn reads_in_bodies_and_sections_are_the_callers() {
    assert_eq!(
        params("{% use Panel %}{{ title }}{% section footer %}{{ f }}{% endsection %}{% enduse %}"),
        ["f", "title"]
    );
}

#[test]
fn children_is_a_parameter_when_it_is_read() {
    assert_eq!(params("<div>{{ children }}</div>"), ["children"]);
    assert_eq!(
        params("{% if children %}<div>{{ children }}</div>{% endif %}"),
        ["children?"]
    );
}

#[test]
fn unguarded_reads_and_placements_outside_text_are_kept_with_their_position() {
    let template = ok("<a title=\"{{ t }}\">{{ b }}</a>\n{{ t }}{% if b %}{{ b }}{% endif %}");
    let t = &template.inferred.params["t"];
    // A read is at its path, after `{{ `.
    assert_eq!(
        t.at,
        Pos {
            line: 1,
            column: 14
        }
    );
    assert_eq!(
        t.unguarded,
        [
            Pos {
                line: 1,
                column: 14
            },
            Pos { line: 2, column: 4 }
        ]
    );
    assert_eq!(
        t.outside_text,
        Some(Pos {
            line: 1,
            column: 14
        })
    );
    let b = &template.inferred.params["b"];
    assert_eq!(b.outside_text, None);
    assert_eq!(
        b.unguarded,
        [Pos {
            line: 1,
            column: 23
        }]
    );
}

#[test]
fn the_guards_around_each_use_tag_are_kept() {
    let template =
        ok("{% if a.b %}{% if not c %}x{% else %}{% use parent /%}{% endif %}{% endif %}");
    let guards: Vec<_> = template.inferred.use_guards.values().collect();
    assert_eq!(guards.len(), 1);
    let names: Vec<&str> = guards[0].iter().map(String::as_str).collect();
    assert_eq!(names, ["a", "c"]);
}

#[test]
fn a_loop_variable_with_the_name_of_a_parameter_is_refused() {
    let error = err("<ul>\n{% for a in a %}<li>{{ a }}</li>{% endfor %}</ul>");
    assert_eq!(error.problems.len(), 1);
    let issue = &error.problems[0];
    assert_eq!(issue.code, Code::ShadowedName);
    assert_eq!(issue.at, Some(Pos { line: 2, column: 4 }));
    assert_eq!(
        issue.message,
        "{% for a in a %}: the loop variable a has the name of a parameter of this component; \
         choose another name"
    );
    // A read after the loop makes the name a parameter too.
    let error = err("{% for x in xs %}{{ x }}{% endfor %}{{ x }}");
    assert_eq!(error.problems[0].code, Code::ShadowedName);
    // So does a guarded test, and a section the component places.
    let error = err("{% for p in ps %}{{ p }}{% endfor %}{% if p %}y{% endif %}");
    assert_eq!(error.problems[0].code, Code::ShadowedName);
    let error =
        err("{% for footer in rows %}{{ footer }}{% endfor %}<footer>{{ footer }}</footer>");
    assert_eq!(error.problems[0].code, Code::ShadowedName);
}

#[test]
fn a_loop_variable_may_hide_an_outer_loop_variable() {
    assert_eq!(
        params("{% for a in rows %}{% for a in a.cells %}{{ a }}{% endfor %}{{ a }}{% endfor %}"),
        ["rows"]
    );
}

#[test]
fn every_shadowing_loop_is_reported() {
    let error = err("{% for a in a %}{% endfor %}\n{% for b in a %}{% endfor %}{{ b }}");
    let codes: Vec<_> = error.problems.iter().map(|issue| issue.code).collect();
    assert_eq!(codes, [Code::ShadowedName, Code::ShadowedName]);
}

#[test]
fn is_none_and_is_not_none_guard_non_none_branches() {
    assert_eq!(
        params("{% if val is none %}—{% else %}{{ val }}{% endif %}"),
        ["val?"]
    );
    assert_eq!(
        params("{% if val is not none %}{{ val }}{% else %}—{% endif %}"),
        ["val?"]
    );
    assert_eq!(
        params("{% if val is none %}{{ val }}{% else %}ok{% endif %}"),
        ["val"]
    );
    assert_eq!(
        params("{% if val is not none %}ok{% else %}{{ val }}{% endif %}"),
        ["val"]
    );
}
