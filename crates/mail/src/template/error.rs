//! Template problems in the email backend: the problem types come from the
//! template core (`hinoki_template::error`); a part maps to the message field
//! it renders, and a template error to a `MailError` of kind `template`.

use hinoki_template::{Part, TemplateError};

use crate::error::{Field, Kind, MailError};

/// The message field a template part renders.
pub(crate) trait PartField {
    fn field(self) -> Field;
}

impl PartField for Part {
    fn field(self) -> Field {
        match self {
            Part::Subject => Field::Subject,
            Part::Text => Field::Text,
            Part::Html => Field::Html,
        }
    }
}

impl From<&TemplateError> for MailError {
    fn from(error: &TemplateError) -> Self {
        let part = error.problems.first().and_then(|problem| problem.part);
        match part {
            Some(part) => MailError::at(Kind::Template, part.field(), None),
            None => MailError::new(Kind::Template),
        }
    }
}

#[cfg(test)]
mod tests {
    use hinoki_template::{Problem, Reason};

    use super::*;

    #[test]
    fn parts_round_trip_and_map_to_message_fields() {
        for part in [Part::Subject, Part::Text, Part::Html] {
            assert_eq!(Part::parse(part.as_str()), Some(part));
        }
        assert_eq!(Part::parse("body"), None);
        assert_eq!(Part::Html.field(), Field::Html);
        assert_eq!(Part::Text.field(), Field::Text);
        assert_eq!(Part::Subject.field(), Field::Subject);
    }

    #[test]
    fn an_error_counts_the_remaining_problems() {
        let problem = || Problem::new(Reason::Syntax).within(Part::Subject, None);
        let mut error = TemplateError::single("welcome", problem());
        assert_eq!(
            error.to_string(),
            "template 'welcome': invalid syntax in subject"
        );
        error.problems.push(problem());
        assert!(error.to_string().ends_with("(and 1 more problem)"));
        error.problems.push(problem());
        assert!(error.to_string().ends_with("(and 2 more problems)"));
        error.truncated = true;
        assert!(error.to_string().ends_with("(and more problems)"));
        let mail = MailError::from(&error);
        assert_eq!(
            (mail.kind, mail.field),
            (Kind::Template, Some(Field::Subject))
        );
        let empty = TemplateError {
            template: "x".to_owned(),
            problems: vec![],
            truncated: false,
        };
        assert_eq!(MailError::from(&empty).field, None);
        assert_eq!(empty.to_string(), "template 'x'");
    }
}
