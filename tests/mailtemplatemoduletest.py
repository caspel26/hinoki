"""Email templates in a running application: registration, the worker's startup
check, sending a rendered message and the counters of a refused render."""

from pathlib import Path

import pytest

from hinoki import Hinoki, Schema, core, http, mail, settings
from hinoki.errors import RegistrationError
from hinoki.mail import TemplateError, TemplateReason
from hinoki.settings import EmailBackend, EmailSettings
from hinoki.testing import ASGIClient


class MailSettings(settings.AppSettings):
    email: EmailSettings


class Greeting(Schema):
    name: str


def memory_settings() -> MailSettings:
    return MailSettings(
        email=EmailSettings(
            backend=EmailBackend.MEMORY, default_sender="noreply@example.com"
        )
    )


def write(
    path: Path, subject: str = "Hi {{ name }}", body: str = "<p>{{ name }}</p>"
) -> Path:
    path.write_text(f"subject = '{subject}'\ntemplate = '{body}'\n")
    return path


def email_module(app: Hinoki) -> mail.EmailModule:
    return next(m for m in app.modules if isinstance(m, mail.EmailModule))


INLINE = mail.Template(
    name="inline", subject="Hi {{ name }}", html="<p>{{ name }}</p>", context=Greeting
)


@http.post("/greet")
async def greet() -> dict[str, str]:
    sent = await mail.asend(
        INLINE.message(Greeting(name="Ada"), to=("ada@example.com",))
    )
    return {"id": sent.message_id}


async def test_a_registered_template_is_sent_with_text_and_html() -> None:
    app = Hinoki(settings=memory_settings(), email_templates=[INLINE])
    app.include(greet)
    async with ASGIClient(app) as client:
        assert (await client.post("/greet")).status == 200
        (sent,) = email_module(app).mailer.outbox

    assert sent.message is not None
    assert sent.message.subject == "Hi Ada"
    assert sent.message.html == "<p>Ada</p>"
    assert sent.message.text == "Ada"
    assert sent.recipients == ("ada@example.com",)


async def test_a_file_template_is_read_and_checked_when_the_worker_starts(
    tmp_path: Path,
) -> None:
    template = mail.Template.file(write(tmp_path / "hello.toml"), context=Greeting)
    app = Hinoki(settings=memory_settings(), email_templates=[template])
    assert not template.loaded
    async with ASGIClient(app):
        with mail.use(email_module(app).mailer):
            rendered = template.render(Greeting(name="Ada"))
    assert rendered.subject == "Hi Ada"


async def test_a_file_template_must_be_registered_to_be_sent(tmp_path: Path) -> None:
    template = mail.Template.file(write(tmp_path / "hello.toml"), context=Greeting)
    app = Hinoki(settings=memory_settings())
    async with ASGIClient(app):
        mailer = email_module(app).mailer
        with mail.use(mailer), pytest.raises(RuntimeError, match="not registered"):
            template.message(Greeting(name="Ada"), to=("ada@example.com",))


async def test_an_unknown_variable_in_a_file_stops_the_worker_before_it_serves(
    tmp_path: Path,
) -> None:
    template = mail.Template.file(
        write(tmp_path / "hello.toml", body="<p>{{ name }} {{ nickname }}</p>"),
        context=Greeting,
    )
    app = Hinoki(settings=memory_settings(), email_templates=[template])

    with pytest.raises(RuntimeError, match="failed to start: TemplateError"):
        async with ASGIClient(app):
            pass


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (None, TemplateReason.UNREADABLE),
        ("x" * (mail.MAX_FILE_BYTES + 1), TemplateReason.TOO_LARGE),
        ("subject = [", TemplateReason.INVALID_FILE),
    ],
)
def test_an_unusable_file_stops_the_mailer_from_opening(
    tmp_path: Path, content: str | None, reason: TemplateReason
) -> None:
    path = tmp_path / "hello.toml"
    if content is not None:
        path.write_text(content)

    with pytest.raises(TemplateError) as caught:
        mail.Mailer(memory_settings().email, [mail.Template.file(path)])

    assert caught.value.reason is reason
    assert str(tmp_path) not in str(caught.value)


def test_an_unknown_variable_in_a_file_names_the_variable(tmp_path: Path) -> None:
    template = mail.Template.file(
        write(tmp_path / "hello.toml", body="<p>{{ name }} {{ nickname }}</p>"),
        context=Greeting,
    )

    with pytest.raises(TemplateError) as caught:
        mail.Mailer(memory_settings().email, [template])

    assert caught.value.reason is TemplateReason.UNKNOWN_VARIABLE
    assert caught.value.variable == "nickname"


def test_registration_refuses_what_cannot_work(tmp_path: Path) -> None:
    other = mail.Template(name="inline", subject="s", html="x")
    with pytest.raises(RegistrationError, match="duplicate"):
        Hinoki(settings=memory_settings(), email_templates=[INLINE, other])
    with pytest.raises(RegistrationError, match="Template objects"):
        Hinoki(settings=memory_settings(), email_templates=["welcome"])  # type: ignore[list-item]
    with pytest.raises(RegistrationError, match="EmailSettings"):
        Hinoki(email_templates=[INLINE])
    with pytest.raises(RegistrationError, match="your own EmailModule"):
        Hinoki(
            settings=memory_settings(),
            modules=[mail.EmailModule(memory_settings().email)],
            email_templates=[INLINE],
        )
    many = [
        mail.Template(name=f"t{i}", subject="s", html="x")
        for i in range(mail.MAX_TEMPLATES + 1)
    ]
    with pytest.raises(RegistrationError, match="at most"):
        Hinoki(settings=memory_settings(), email_templates=many)


async def test_an_own_email_module_takes_its_templates() -> None:
    module = mail.EmailModule(memory_settings().email, templates=[INLINE])
    app = Hinoki(settings=memory_settings(), modules=[module])
    app.include(greet)

    assert module.templates == (INLINE,)
    async with ASGIClient(app) as client:
        assert (await client.post("/greet")).status == 200


async def test_a_refused_render_counts_as_a_failed_send_only_with_a_mailer() -> None:
    untyped = mail.Template(name="notice", subject="{{ day }}", html="<p>x</p>")
    app = Hinoki(settings=memory_settings())
    async with ASGIClient(app):
        mailer = email_module(app).mailer
        token = mail.mailer_var.set(mailer)
        try:
            with pytest.raises(TemplateError):
                untyped.message({}, to=("ada@example.com",))
        finally:
            mail.mailer_var.reset(token)
        assert mailer.stats()["failed"] == 1

    with pytest.raises(TemplateError):
        untyped.message({}, to=("ada@example.com",))


def test_template_comments_are_stripped_and_unclosed_comment_is_refused() -> None:
    template = mail.Template(
        name="commented",
        subject="Hi {# inline #}{{ name }}",
        html="{# standalone comment #}\n<p>Hello {# mid #}{{ name }}</p>",
        context=Greeting,
    )
    rendered = template.render(Greeting(name="Ada"))
    assert rendered.subject == "Hi Ada"
    assert rendered.html == "<p>Hello Ada</p>"
    assert "#" not in rendered.text

    with pytest.raises(TemplateError) as caught:
        mail.Template(
            name="unclosed_comment",
            subject="Hi",
            html="<p>{# unclosed</p>",
        )
    assert caught.value.reason is TemplateReason.UNCLOSED_TAG


def test_layout_inline_and_from_toml_wrap_html_and_text() -> None:
    inline_layout = mail.Layout(
        name="base",
        html=(
            "<html><body><header>H</header>{% content %}"
            "<footer>F</footer></body></html>"
        ),
    )
    template = mail.Template(
        name="welcome",
        subject="Hi {{ name }}",
        html="<p>Welcome {{ name }}</p>",
        context=Greeting,
        layout=inline_layout,
    )
    rendered = template.render(Greeting(name="Ada"))
    assert rendered.html == (
        "<html><body><header>H</header><p>Welcome Ada</p>"
        "<footer>F</footer></body></html>"
    )
    assert "H" in rendered.text
    assert "Welcome Ada" in rendered.text
    assert "F" in rendered.text

    toml_layout = mail.Layout.from_toml(
        'description = "Brand"\n'
        'template = "<div>{% content %}</div>"\n'
        'text = "--\\n{% content %}\\n--"',
        name="brand",
    )
    assert toml_layout.loaded
    assert toml_layout.description == "Brand"
    explicit = mail.Template.from_toml(
        'subject = "Hi {{ name }}"\n'
        'template = "<p>{{ name }}</p>"\n'
        'text = "Hi {{ name }}"',
        name="explicit",
        context=Greeting,
        layout=toml_layout,
    )
    explicit_rendered = explicit.render(Greeting(name="Ada"))
    assert explicit_rendered.html == "<div><p>Ada</p></div>"
    assert explicit_rendered.text == "--\nHi Ada--"


async def test_layout_file_defers_io_until_lifespan_and_refuses_inline_template(
    tmp_path: Path,
) -> None:
    layout_path = tmp_path / "base.toml"
    layout_path.write_text(
        'description = "Base"\ntemplate = "<main>{% content %}</main>"\n'
    )
    layout = mail.Layout.file(layout_path)
    assert not layout.loaded
    assert layout.path == layout_path

    with pytest.raises(TypeError, match="inline Template"):
        mail.Template(name="bad", subject="Hi", html="<p>x</p>", layout=layout)

    template = mail.Template.file(
        write(tmp_path / "hello.toml"), context=Greeting, layout=layout
    )
    assert not template.loaded
    assert not layout.loaded

    app = Hinoki(settings=memory_settings(), email_templates=[template])
    async with ASGIClient(app):
        with mail.use(email_module(app).mailer):
            rendered = template.render(Greeting(name="Ada"))
    assert rendered.html == "<main><p>Ada</p></main>"
    assert layout.description == "Base"


def test_layout_validation_and_xss_across_boundary(tmp_path: Path) -> None:
    for bad_html in (
        "<div>no content marker</div>",
        "<div>{% content %}{% content %}</div>",
        "<div>{{ name }}{% content %}</div>",
    ):
        with pytest.raises(TemplateError):
            mail.Layout(name="bad", html=bad_html)

    with pytest.raises(TemplateError) as bad_key:
        mail.Layout.from_toml('template = "{% content %}"\nunknown = "x"', name="k")
    assert bad_key.value.reason is TemplateReason.INVALID_FILE

    with pytest.raises(TemplateError) as too_large:
        mail.Layout.from_toml("x" * (mail.MAX_FILE_BYTES + 1), name="big")
    assert too_large.value.reason is TemplateReason.TOO_LARGE

    missing_layout = mail.Layout.file(tmp_path / "missing.toml")
    with pytest.raises(TemplateError) as unreadable:
        mail.Mailer(
            memory_settings().email,
            [mail.Template.file(write(tmp_path / "t.toml"), layout=missing_layout)],
        )
    assert unreadable.value.reason is TemplateReason.UNREADABLE

    script_layout = mail.Layout(name="script", html="<script>{% content %}</script>")
    with pytest.raises(TemplateError) as xss:
        mail.Template(
            name="xss",
            subject="s",
            html="{{ name }}",
            context=Greeting,
            layout=script_layout,
        )
    assert xss.value.reason is TemplateReason.UNSAFE_CONTEXT


def test_layout_type_validation_and_binding_rejects_orphan_layout_text(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="layout_text requires layout_html"):
        core.MailTemplate(
            "orphan",
            "Hi",
            "<p>x</p>",
            layout_html=None,
            layout_text="{% content %}",
        )

    for bad_layout in ("base.toml", 123):
        with pytest.raises(TypeError, match=r"layout must be a hinoki\.mail\.Layout"):
            mail.Template(  # type: ignore[call-overload]
                name="bad",
                subject="Hi",
                html="<p>x</p>",
                layout=bad_layout,
            )
        with pytest.raises(TypeError, match=r"layout must be a hinoki\.mail\.Layout"):
            mail.Template.file(  # type: ignore[call-overload]
                tmp_path / "t.toml",
                layout=bad_layout,
            )
        with pytest.raises(TypeError, match=r"layout must be a hinoki\.mail\.Layout"):
            mail.Template.from_toml(  # type: ignore[call-overload]
                'subject = "Hi"\ntemplate = "<p>x</p>"',
                name="bad",
                layout=bad_layout,
            )


MULTI_LOCALE_TOML = """
description = "Localized greeting"
default_locale = "en"

[locales.en]
subject = "Hi {{ name }}"
template = "<p>Hello {{ name }}</p>"
text = "Hello {{ name }}"

[locales.it]
subject = "Ciao {{ name }}"
template = "<p>Ciao {{ name }}</p>"

[locales.pt_BR]
subject = "Oi {{ name }}"
template = "<p>Ola {{ name }}</p>"
"""


def test_multilocale_from_toml_and_locale_resolution() -> None:
    template = mail.Template.from_toml(
        MULTI_LOCALE_TOML, name="welcome", context=Greeting
    )
    assert template.loaded
    assert template.description == "Localized greeting"
    assert template.locales == ("en", "it", "pt-br")

    ctx = Greeting(name="Ada")
    assert template.render(ctx).subject == "Hi Ada"
    assert template.render(ctx, locale=None).subject == "Hi Ada"
    assert template.render(ctx, locale="IT").subject == "Ciao Ada"
    assert template.render(ctx, locale="it-CH").subject == "Ciao Ada"
    assert template.render(ctx, locale="pt_BR").subject == "Oi Ada"
    assert template.render(ctx, locale="fr-FR").subject == "Hi Ada"

    untyped = mail.Template.from_toml(MULTI_LOCALE_TOML, name="welcome_free")
    assert untyped.render({"name": "Ada"}, locale="it").subject == "Ciao Ada"

    assert INLINE.locales == ()
    assert INLINE.render(ctx, locale="it").subject == "Hi Ada"

    for bad_locale in (123, ["it"]):
        with pytest.raises(TypeError, match="locale must be a string or None"):
            template.render(ctx, locale=bad_locale)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="locale must be a string or None"):
            INLINE.render(ctx, locale=bad_locale)  # type: ignore[arg-type]


async def test_multilocale_file_and_message_send(tmp_path: Path) -> None:
    path = tmp_path / "welcome.toml"
    path.write_text(MULTI_LOCALE_TOML)
    template = mail.Template.file(path, context=Greeting)
    assert not template.loaded
    assert template.locales == ()

    app = Hinoki(settings=memory_settings(), email_templates=[template])
    async with ASGIClient(app):
        mailer = email_module(app).mailer
        with mail.use(mailer):
            sent = await mail.asend(
                template.message(
                    Greeting(name="Ada"), to=("ada@example.com",), locale="it-CH"
                )
            )
            assert sent.message is not None
            assert sent.message.subject == "Ciao Ada"
            assert sent.message.html == "<p>Ciao Ada</p>"

            sent_pt = await mail.asend(
                template.message(
                    Greeting(name="Ada"), to=("ada@example.com",), locale="pt_BR"
                )
            )
            assert sent_pt.message is not None
            assert sent_pt.message.subject == "Oi Ada"


async def test_multilocale_sync_send(tmp_path: Path) -> None:
    path = tmp_path / "welcome.toml"
    path.write_text(MULTI_LOCALE_TOML)
    template = mail.Template.file(path, context=Greeting)

    @http.post("/greet-it")
    def greet_it() -> dict[str, str]:
        sent = mail.send(
            template.message(Greeting(name="Ada"), to=("ada@example.com",), locale="it")
        )
        return {"id": sent.message_id}

    app = Hinoki(settings=memory_settings(), email_templates=[template])
    app.include(greet_it)
    async with ASGIClient(app) as client:
        assert (await client.post("/greet-it")).status == 200
        (sent,) = email_module(app).mailer.outbox
    assert sent.message is not None
    assert sent.message.subject == "Ciao Ada"


def test_multilocale_schema_verification_checks_every_locale(
    tmp_path: Path,
) -> None:
    bad_it = """
default_locale = "en"

[locales.en]
subject = "Hi {{ name }}"
template = "<p>{{ name }}</p>"

[locales.it]
subject = "Ciao {{ name }}"
template = "<p>{{ name }} {{ nickname }}</p>"
"""
    with pytest.raises(TemplateError) as caught:
        mail.Template.from_toml(bad_it, name="welcome", context=Greeting)
    assert caught.value.template == "welcome[it]"
    assert caught.value.reason is TemplateReason.UNKNOWN_VARIABLE

    path = tmp_path / "welcome.toml"
    path.write_text(bad_it)
    file_tpl = mail.Template.file(path, context=Greeting)
    with pytest.raises(TemplateError) as load_err:
        file_tpl.load()
    assert load_err.value.template == "welcome[it]"

    with pytest.raises(TemplateError) as mailer_err:
        mail.Mailer(memory_settings().email, [file_tpl])
    assert mailer_err.value.template == "welcome[it]"


@pytest.mark.parametrize(
    ("toml_source", "variable"),
    [
        (
            'default_locale = "en"\nsubject = "Hi"\n'
            '[locales.en]\nsubject = "Hi"\ntemplate = "<p>x</p>"\n',
            "subject",
        ),
        (
            '[locales.en]\nsubject = "Hi"\ntemplate = "<p>x</p>"\n',
            "default_locale",
        ),
        (
            'default_locale = "fr"\n'
            '[locales.en]\nsubject = "Hi"\ntemplate = "<p>x</p>"\n',
            "default_locale",
        ),
        ('default_locale = "en"\n[locales]\n', "locales"),
        (
            'default_locale = "en"\n'
            '[locales."bad tag"]\nsubject = "Hi"\ntemplate = "<p>x</p>"\n',
            "bad tag",
        ),
        (
            'default_locale = "en-US"\n'
            '[locales.en-US]\nsubject = "Hi"\ntemplate = "<p>x</p>"\n'
            '[locales.en_us]\nsubject = "Hi"\ntemplate = "<p>x</p>"\n',
            "en_us",
        ),
        (
            'default_locale = "en"\n'
            '[locales.en]\nsubject = "Hi"\ntemplate = "<p>x</p>"\nextra = "1"\n',
            "extra",
        ),
    ],
)
def test_multilocale_toml_validation_errors(toml_source: str, variable: str) -> None:
    with pytest.raises(TemplateError) as caught:
        mail.Template.from_toml(toml_source, name="bad")
    assert caught.value.reason is TemplateReason.INVALID_FILE
    assert caught.value.variable == variable


def test_multilocale_rejects_more_than_max_locales() -> None:
    blocks = "\n".join(
        f'[locales.l{i}]\nsubject = "s"\ntemplate = "<p>x</p>"'
        for i in range(mail.MAX_LOCALES + 1)
    )
    source = f'default_locale = "l0"\n{blocks}\n'
    with pytest.raises(TemplateError) as caught:
        mail.Template.from_toml(source, name="too_many")
    assert caught.value.reason is TemplateReason.INVALID_FILE
    assert caught.value.variable == "locales"


def test_multilocale_layout_composition_and_validation(tmp_path: Path) -> None:
    layout_toml = """
description = "Multi layout"
default_locale = "en"

[locales.en]
template = "<div lang='en'>{% content %}</div>"
text = "EN: {% content %}"

[locales.it]
template = "<div lang='it'>{% content %}</div>"
"""
    layout = mail.Layout.from_toml(layout_toml, name="base")
    assert layout.load()[0] == "<div lang='en'>{% content %}</div>"
    assert layout.load(locale="it-CH")[0] == "<div lang='it'>{% content %}</div>"

    multi_tpl = mail.Template.from_toml(
        MULTI_LOCALE_TOML, name="welcome", context=Greeting, layout=layout
    )
    ctx = Greeting(name="Ada")
    assert multi_tpl.render(ctx).html == "<div lang='en'><p>Hello Ada</p></div>"
    assert (
        multi_tpl.render(ctx, locale="it").html
        == "<div lang='it'><p>Ciao Ada</p></div>"
    )
    assert (
        multi_tpl.render(ctx, locale="pt-BR").html
        == "<div lang='en'><p>Ola Ada</p></div>"
    )

    single_tpl = mail.Template(
        name="single",
        subject="Hi {{ name }}",
        html="<p>{{ name }}</p>",
        context=Greeting,
        layout=layout,
    )
    assert single_tpl.render(ctx).html == "<div lang='en'><p>Ada</p></div>"

    single_layout = mail.Layout(name="sbase", html="<main>{% content %}</main>")
    multi_with_single = mail.Template.from_toml(
        MULTI_LOCALE_TOML, name="ms", context=Greeting, layout=single_layout
    )
    assert (
        multi_with_single.render(ctx, locale="it").html
        == "<main><p>Ciao Ada</p></main>"
    )

    layout_path = tmp_path / "base.toml"
    layout_path.write_text(layout_toml)
    tpl_path = tmp_path / "welcome.toml"
    tpl_path.write_text(MULTI_LOCALE_TOML)
    file_tpl = mail.Template.file(
        tpl_path, context=Greeting, layout=mail.Layout.file(layout_path)
    )
    assert (
        file_tpl.load(locale="it").render(file_tpl.context_tree(ctx))[2]
        == "<div lang='it'><p>Ciao Ada</p></div>"
    )

    bad_layout_toml = """
default_locale = "en"

[locales.en]
template = "<div>{% content %}</div>"

[locales.it]
template = "<div>no marker</div>"
"""
    with pytest.raises(TemplateError) as caught:
        mail.Layout.from_toml(bad_layout_toml, name="base")
    assert caught.value.template == "base[it]"
