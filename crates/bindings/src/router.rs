//! Path router: the first real unit of the native request core.
//!
//! Pure Rust, no I/O and no Python types, so it is tested with plain
//! `cargo test`. Templates use `{name}` segments; literal segments win over
//! parameter segments, with backtracking when a literal branch dead-ends. A
//! last segment written `{*name}` is a tail: it matches one or more remaining
//! non-empty segments, its value is that remainder joined with `/`, and it is
//! tried only after the literal and parameter branches of its node.

use std::collections::HashMap;
use std::fmt;

#[derive(Debug, PartialEq, Eq)]
pub enum RouteError {
    /// Template must start with `/` and contain no empty or malformed segments.
    InvalidTemplate(String),
    /// The same method + equivalent path shape was already registered.
    Duplicate { method: String, template: String },
    /// Two templates use different parameter names at the same position.
    ParamConflict { template: String, existing: String },
    /// The same parameter name appears twice in one template.
    RepeatedParam { template: String, name: String },
}

impl fmt::Display for RouteError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidTemplate(t) => write!(f, "invalid path template {t:?}"),
            Self::Duplicate { method, template } => {
                write!(f, "duplicate route {method} {template}")
            }
            Self::RepeatedParam { template, name } => {
                write!(f, "parameter {{{name}}} repeated in {template:?}")
            }
            Self::ParamConflict { template, existing } => write!(
                f,
                "path parameter in {template:?} conflicts with existing parameter {{{existing}}}"
            ),
        }
    }
}

impl std::error::Error for RouteError {}

#[derive(Debug, PartialEq, Eq)]
pub enum Match {
    Found {
        action: u32,
        params: Vec<(String, String)>,
    },
    /// The path exists for other methods only.
    MethodNotAllowed {
        allowed: Vec<String>,
    },
    NotFound,
}

#[derive(Default)]
struct Node {
    literals: HashMap<String, Node>,
    param: Option<(String, Box<Node>)>,
    /// The `{*name}` tail of this node and the actions it serves by method.
    tail: Option<(String, HashMap<String, u32>)>,
    actions: HashMap<String, u32>,
    slash_actions: HashMap<String, u32>,
}

impl Node {
    fn actions_for(&self, trailing: bool) -> &HashMap<String, u32> {
        if trailing {
            &self.slash_actions
        } else {
            &self.actions
        }
    }

    fn actions_for_mut(&mut self, trailing: bool) -> &mut HashMap<String, u32> {
        if trailing {
            &mut self.slash_actions
        } else {
            &mut self.actions
        }
    }
}

/// One segment of a route template.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Segment<'a> {
    Literal(&'a str),
    Param(&'a str),
    Tail(&'a str),
}

#[derive(Default)]
pub struct Router {
    root: Node,
}

fn segments(template: &str) -> Option<(Vec<&str>, bool)> {
    let rest = template.strip_prefix('/')?;
    if rest.is_empty() {
        return Some((Vec::new(), false));
    }
    let (body, trailing) = match rest.strip_suffix('/') {
        Some(trimmed) => (trimmed, true),
        None => (rest, false),
    };
    if body.is_empty() {
        return None;
    }
    let parts: Vec<&str> = body.split('/').collect();
    parts
        .iter()
        .all(|s| !s.is_empty())
        .then_some((parts, trailing))
}

fn segment(seg: &str) -> Result<Segment<'_>, ()> {
    match (seg.starts_with('{'), seg.ends_with('}')) {
        (true, true) if seg.len() > 2 && !seg[1..seg.len() - 1].contains(['{', '}']) => {
            let inner = &seg[1..seg.len() - 1];
            match inner.strip_prefix('*') {
                Some(name) if !name.is_empty() && !name.contains('*') => Ok(Segment::Tail(name)),
                Some(_) => Err(()),
                None => Ok(Segment::Param(inner)),
            }
        }
        (false, false) if !seg.contains(['{', '}']) => Ok(Segment::Literal(seg)),
        _ => Err(()),
    }
}

/// The parsed segments of a template; a tail is allowed only last and never
/// with a trailing slash.
fn parsed(template: &str) -> Option<(Vec<Segment<'_>>, bool)> {
    let (raw, trailing) = segments(template)?;
    let parts = raw
        .into_iter()
        .map(segment)
        .collect::<Result<Vec<_>, ()>>()
        .ok()?;
    let bad_tail = parts
        .iter()
        .enumerate()
        .any(|(i, part)| matches!(part, Segment::Tail(_)) && (trailing || i + 1 < parts.len()));
    (!bad_tail).then_some((parts, trailing))
}

impl Router {
    pub fn new() -> Self {
        Self::default()
    }

    /// The parameter names encoded in a route template, in path order.
    pub fn parameter_names(template: &str) -> Result<Vec<String>, RouteError> {
        let (parts, _) =
            parsed(template).ok_or_else(|| RouteError::InvalidTemplate(template.to_owned()))?;
        Ok(parts
            .into_iter()
            .filter_map(|part| match part {
                Segment::Param(name) | Segment::Tail(name) => Some(name.to_owned()),
                Segment::Literal(_) => None,
            })
            .collect())
    }

    pub fn add(&mut self, method: &str, template: &str, action: u32) -> Result<(), RouteError> {
        let (parts, trailing) =
            parsed(template).ok_or_else(|| RouteError::InvalidTemplate(template.to_owned()))?;
        let method = method.to_ascii_uppercase();
        let mut node = &mut self.root;
        let mut seen: Vec<&str> = Vec::new();
        for part in parts {
            if let Segment::Param(name) | Segment::Tail(name) = part {
                if seen.contains(&name) {
                    return Err(RouteError::RepeatedParam {
                        template: template.to_owned(),
                        name: name.to_owned(),
                    });
                }
                seen.push(name);
            }
            let actions = match part {
                Segment::Literal(seg) => {
                    node = node.literals.entry(seg.to_owned()).or_default();
                    continue;
                }
                Segment::Param(name) => {
                    node = Self::param_child(node, name, template)?;
                    continue;
                }
                Segment::Tail(name) => Self::tail_actions(node, name, template)?,
            };
            return Self::insert(actions, method, template, action);
        }
        Self::insert(node.actions_for_mut(trailing), method, template, action)
    }

    /// The `{name}` child of `node`, created when it is the first parameter
    /// there. A parameter beside a tail, or under another name, is refused.
    fn param_child<'n>(
        node: &'n mut Node,
        name: &str,
        template: &str,
    ) -> Result<&'n mut Node, RouteError> {
        if node.tail.is_some() {
            return Err(RouteError::InvalidTemplate(template.to_owned()));
        }
        let (existing, child) = node
            .param
            .get_or_insert_with(|| (name.to_owned(), Box::default()));
        if existing != name {
            return Err(RouteError::ParamConflict {
                template: template.to_owned(),
                existing: existing.clone(),
            });
        }
        Ok(child)
    }

    /// The actions of the `{*name}` tail of `node`. A tail beside a parameter,
    /// or under another name, is refused.
    fn tail_actions<'n>(
        node: &'n mut Node,
        name: &str,
        template: &str,
    ) -> Result<&'n mut HashMap<String, u32>, RouteError> {
        if node.param.is_some() {
            return Err(RouteError::InvalidTemplate(template.to_owned()));
        }
        let (existing, actions) = node
            .tail
            .get_or_insert_with(|| (name.to_owned(), HashMap::new()));
        if existing != name {
            return Err(RouteError::ParamConflict {
                template: template.to_owned(),
                existing: existing.clone(),
            });
        }
        Ok(actions)
    }

    fn insert(
        actions: &mut HashMap<String, u32>,
        method: String,
        template: &str,
        action: u32,
    ) -> Result<(), RouteError> {
        if actions.contains_key(&method) {
            return Err(RouteError::Duplicate {
                method,
                template: template.to_owned(),
            });
        }
        actions.insert(method, action);
        Ok(())
    }

    pub fn find(&self, method: &str, path: &str) -> Match {
        let Some((segs, trailing)) = segments(path) else {
            return Match::NotFound;
        };
        let method = method.to_ascii_uppercase();
        let mut params = Vec::new();
        if let Some(action) = Self::walk(&self.root, &segs, trailing, &method, &mut params) {
            return Match::Found { action, params };
        }
        let mut pairs = Vec::new();
        Self::collect_methods(&self.root, &segs, trailing, &mut pairs);
        if pairs.is_empty() {
            return Match::NotFound;
        }
        pairs.sort_by_key(|(_, action)| *action);
        let mut allowed: Vec<String> = Vec::with_capacity(pairs.len());
        for (method, _) in pairs {
            if !allowed.contains(&method) {
                allowed.push(method);
            }
        }
        Match::MethodNotAllowed { allowed }
    }

    /// Depth-first match that backtracks when a branch lacks the method.
    fn walk(
        node: &Node,
        segs: &[&str],
        trailing: bool,
        method: &str,
        params: &mut Vec<(String, String)>,
    ) -> Option<u32> {
        let Some((head, tail)) = segs.split_first() else {
            return node.actions_for(trailing).get(method).copied();
        };
        if let Some(action) = node
            .literals
            .get(*head)
            .and_then(|child| Self::walk(child, tail, trailing, method, params))
        {
            return Some(action);
        }
        if let Some((name, child)) = node.param.as_ref() {
            params.push((name.clone(), (*head).to_owned()));
            let found = Self::walk(child, tail, trailing, method, params);
            if found.is_some() {
                return found;
            }
            params.pop();
        }
        Self::tail_match(node, segs, trailing, method, params)
    }

    /// The tail of `node`, the last resort: it takes every remaining segment
    /// (there is at least one), joined with `/` as they came. Never matches a
    /// path ending in `/`.
    fn tail_match(
        node: &Node,
        segs: &[&str],
        trailing: bool,
        method: &str,
        params: &mut Vec<(String, String)>,
    ) -> Option<u32> {
        if trailing {
            return None;
        }
        let (name, actions) = node.tail.as_ref()?;
        let action = actions.get(method).copied()?;
        params.push((name.clone(), segs.join("/")));
        Some(action)
    }

    /// `(method, action)` pairs of every route whose path shape matches, over all branches.
    fn collect_methods(node: &Node, segs: &[&str], trailing: bool, out: &mut Vec<(String, u32)>) {
        let Some((head, tail)) = segs.split_first() else {
            out.extend(
                node.actions_for(trailing)
                    .iter()
                    .map(|(method, action)| (method.clone(), *action)),
            );
            return;
        };
        if let Some(child) = node.literals.get(*head) {
            Self::collect_methods(child, tail, trailing, out);
        }
        if let Some((_, child)) = node.param.as_ref() {
            Self::collect_methods(child, tail, trailing, out);
        }
        if !trailing {
            if let Some((_, actions)) = node.tail.as_ref() {
                out.extend(
                    actions
                        .iter()
                        .map(|(method, action)| (method.clone(), *action)),
                );
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn router() -> Router {
        let mut r = Router::new();
        r.add("GET", "/posts", 1).unwrap();
        r.add("POST", "/posts", 2).unwrap();
        r.add("GET", "/posts/{post_id}", 3).unwrap();
        r.add("POST", "/posts/{post_id}/publish", 4).unwrap();
        r.add("GET", "/posts/featured", 5).unwrap();
        r.add("GET", "/", 6).unwrap();
        r
    }

    #[test]
    fn extracts_template_parameters_in_path_order() {
        assert_eq!(
            Router::parameter_names("/items/{item_id}/owners/{owner_id}").unwrap(),
            ["item_id", "owner_id"]
        );
        assert!(Router::parameter_names("/items/{bad").is_err());
    }

    fn found(action: u32, params: &[(&str, &str)]) -> Match {
        Match::Found {
            action,
            params: params
                .iter()
                .map(|(k, v)| ((*k).into(), (*v).into()))
                .collect(),
        }
    }

    #[test]
    fn matches_static_and_param_routes() {
        let r = router();
        assert_eq!(r.find("GET", "/"), found(6, &[]));
        assert_eq!(r.find("get", "/posts"), found(1, &[]));
        assert_eq!(r.find("GET", "/posts/42"), found(3, &[("post_id", "42")]));
        assert_eq!(
            r.find("POST", "/posts/42/publish"),
            found(4, &[("post_id", "42")])
        );
    }

    #[test]
    fn literal_wins_over_parameter() {
        assert_eq!(router().find("GET", "/posts/featured"), found(5, &[]));
    }

    #[test]
    fn backtracks_when_literal_branch_dead_ends() {
        // `/posts/featured` has no `/publish` child, the param branch does.
        assert_eq!(
            router().find("POST", "/posts/featured/publish"),
            found(4, &[("post_id", "featured")])
        );
    }

    #[test]
    fn reports_method_not_allowed_in_registration_order() {
        assert_eq!(
            router().find("DELETE", "/posts"),
            Match::MethodNotAllowed {
                allowed: vec!["GET".into(), "POST".into()]
            }
        );
        let mut r = Router::new();
        r.add("POST", "/items", 1).unwrap();
        r.add("GET", "/items", 2).unwrap();
        r.add("DELETE", "/items", 3).unwrap();
        assert_eq!(
            r.find("PUT", "/items"),
            Match::MethodNotAllowed {
                allowed: vec!["POST".into(), "GET".into(), "DELETE".into()]
            }
        );
    }

    #[test]
    fn falls_back_to_a_parameter_route_when_the_literal_lacks_the_method() {
        let mut r = router();
        r.add("DELETE", "/posts/{post_id}", 7).unwrap();
        // `/posts/featured` only has GET, but DELETE matches `{post_id}`.
        assert_eq!(
            r.find("DELETE", "/posts/featured"),
            found(7, &[("post_id", "featured")])
        );
        // 405 lists the methods of every branch matching the path in registration order.
        assert_eq!(
            r.find("PATCH", "/posts/featured"),
            Match::MethodNotAllowed {
                allowed: vec!["GET".into(), "DELETE".into()]
            }
        );
    }

    #[test]
    fn rejects_repeated_parameter_names() {
        let mut r = Router::new();
        assert!(matches!(
            r.add("GET", "/a/{x}/b/{x}", 1),
            Err(RouteError::RepeatedParam { .. })
        ));
    }

    #[test]
    fn unknown_or_malformed_paths_are_not_found() {
        let r = router();
        assert_eq!(r.find("GET", "/nope"), Match::NotFound);
        assert_eq!(r.find("GET", "/posts//1"), Match::NotFound);
        assert_eq!(r.find("GET", "posts"), Match::NotFound);
        // An intermediate node without handlers is not a route.
        assert_eq!(r.find("GET", "/posts/1/"), Match::NotFound);
    }

    fn tail_router() -> Router {
        let mut r = Router::new();
        r.add("GET", "/static/{*path}", 1).unwrap();
        r.add("GET", "/static/app.css", 2).unwrap();
        r.add("POST", "/static/upload", 3).unwrap();
        r
    }

    #[test]
    fn a_tail_takes_one_or_more_remaining_segments() {
        let r = tail_router();
        assert_eq!(r.find("GET", "/static/x.js"), found(1, &[("path", "x.js")]));
        assert_eq!(
            r.find("GET", "/static/sub/deep/x.js"),
            found(1, &[("path", "sub/deep/x.js")])
        );
        // The raw text is kept: decoding is the caller's.
        assert_eq!(
            r.find("GET", "/static/sub%2Fx.js"),
            found(1, &[("path", "sub%2Fx.js")])
        );
        assert_eq!(r.find("GET", "/static"), Match::NotFound);
        assert_eq!(r.find("GET", "/static/"), Match::NotFound);
        assert_eq!(r.find("GET", "/static//etc/passwd"), Match::NotFound);
        assert_eq!(r.find("GET", "/static/sub//x.js"), Match::NotFound);
        assert_eq!(
            Router::parameter_names("/a/{id}/{*rest}").unwrap(),
            ["id", "rest"]
        );
    }

    #[test]
    fn literal_routes_win_over_a_tail() {
        let r = tail_router();
        assert_eq!(r.find("GET", "/static/app.css"), found(2, &[]));
        // The literal lacks GET, so the tail answers it.
        assert_eq!(
            r.find("GET", "/static/upload"),
            found(1, &[("path", "upload")])
        );
        assert_eq!(
            r.find("PUT", "/static/upload"),
            Match::MethodNotAllowed {
                allowed: vec!["GET".into(), "POST".into()]
            }
        );
        assert_eq!(
            r.find("DELETE", "/static/a/b"),
            Match::MethodNotAllowed {
                allowed: vec!["GET".into()]
            }
        );
    }

    #[test]
    fn a_literal_branch_that_dead_ends_falls_back_to_the_tail() {
        let mut r = tail_router();
        r.add("GET", "/static/sub/{name}/raw", 4).unwrap();
        assert_eq!(
            r.find("GET", "/static/sub/x/raw"),
            found(4, &[("name", "x")])
        );
        assert_eq!(
            r.find("GET", "/static/sub/x"),
            found(1, &[("path", "sub/x")])
        );
    }

    #[test]
    fn misplaced_or_conflicting_tails_are_refused() {
        let mut r = tail_router();
        for bad in [
            "/a/{*rest}/b",
            "/a/{*x}/{*y}",
            "/a/{*}",
            "/a/{**x}",
            "/a/{*x*}",
        ] {
            assert!(
                matches!(r.add("GET", bad, 9), Err(RouteError::InvalidTemplate(_))),
                "{bad}"
            );
            assert!(Router::parameter_names(bad).is_err(), "{bad}");
        }
        // A tail beside a parameter at the same node, in either order.
        assert!(matches!(
            r.add("GET", "/static/{name}", 9),
            Err(RouteError::InvalidTemplate(_))
        ));
        r.add("GET", "/posts/{post_id}", 5).unwrap();
        assert!(matches!(
            r.add("GET", "/posts/{*rest}", 9),
            Err(RouteError::InvalidTemplate(_))
        ));
        assert!(matches!(
            r.add("POST", "/static/{*other}", 9),
            Err(RouteError::ParamConflict { .. })
        ));
        assert!(matches!(
            r.add("GET", "/static/{*path}", 9),
            Err(RouteError::Duplicate { .. })
        ));
        assert!(matches!(
            r.add("GET", "/files/{path}/{*path}", 9),
            Err(RouteError::RepeatedParam { .. })
        ));
        r.add("POST", "/static/{*path}", 6).unwrap();
        assert_eq!(r.find("POST", "/static/a/b"), found(6, &[("path", "a/b")]));
    }

    #[test]
    fn rejects_duplicates_conflicts_and_bad_templates() {
        let mut r = router();
        assert!(matches!(
            r.add("GET", "/posts/{other}", 9),
            Err(RouteError::ParamConflict { .. })
        ));
        assert!(matches!(
            r.add("get", "/posts", 9),
            Err(RouteError::Duplicate { .. })
        ));
        for bad in [
            "posts",
            "//",
            "/login//",
            "/a//b",
            "/a/{}",
            "/a/{x",
            "/a/x}y",
            "/a/{b{c}}",
            "/files/{*p}/",
        ] {
            assert!(
                matches!(r.add("GET", bad, 9), Err(RouteError::InvalidTemplate(_))),
                "{bad}"
            );
        }
    }

    #[test]
    fn trailing_slash_routes_are_distinct_and_exact() {
        let mut r = Router::new();
        r.add("GET", "/", 1).unwrap();
        r.add("GET", "/login", 2).unwrap();
        r.add("POST", "/login", 3).unwrap();
        r.add("GET", "/login/", 4).unwrap();
        r.add("PUT", "/login/", 5).unwrap();
        r.add("GET", "/users/{id}/", 6).unwrap();

        assert_eq!(r.find("GET", "/"), found(1, &[]));
        assert_eq!(r.find("GET", "//"), Match::NotFound);
        assert_eq!(r.find("GET", "/login"), found(2, &[]));
        assert_eq!(r.find("POST", "/login"), found(3, &[]));
        assert_eq!(r.find("GET", "/login/"), found(4, &[]));
        assert_eq!(r.find("PUT", "/login/"), found(5, &[]));
        assert_eq!(r.find("GET", "/login//"), Match::NotFound);

        // Separate 405 Allow lists for /login vs /login/.
        assert_eq!(
            r.find("DELETE", "/login"),
            Match::MethodNotAllowed {
                allowed: vec!["GET".into(), "POST".into()]
            }
        );
        assert_eq!(
            r.find("DELETE", "/login/"),
            Match::MethodNotAllowed {
                allowed: vec!["GET".into(), "PUT".into()]
            }
        );

        // Parameter capture on trailing-slash route; non-slash misses.
        assert_eq!(r.find("GET", "/users/42/"), found(6, &[("id", "42")]));
        assert_eq!(r.find("GET", "/users/42"), Match::NotFound);
        assert_eq!(Router::parameter_names("/users/{id}/").unwrap(), ["id"]);

        // Duplicate on trailing-slash template is refused.
        assert!(matches!(
            r.add("GET", "/login/", 99),
            Err(RouteError::Duplicate { .. })
        ));
    }

    #[test]
    fn tail_route_never_matches_trailing_slash() {
        let r = tail_router();
        assert_eq!(r.find("GET", "/static/a/"), Match::NotFound);
        assert_eq!(r.find("POST", "/static/a/"), Match::NotFound);
        assert_eq!(r.find("GET", "/static/a/b/"), Match::NotFound);
    }
}
