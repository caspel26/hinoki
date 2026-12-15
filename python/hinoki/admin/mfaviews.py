"""The second-factor pages of the admin's own users.

Every view here names no access policy and resolves the session itself, because a
password-only sign-in has no ``AdminSession`` and must reach these pages (and nothing
else). Each view says which kinds of session it serves:

* ``full``: a signed-in user, who may turn the factor on or off;
* ``mfa``: a correct password that owes a code (the challenge, and sign-out);
* ``enroll``: a correct password where the admin requires a factor that is not set up.

Anything else is sent where it belongs. A second factor completes a sign-in only by
swapping the pending row for a full session with a new token.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from hinoki.admin.authviews import (
    EXPIRED,
    MAX_NAME,
    MAX_SECRET,
    field,
    page,
    redirect,
    secure,
    session_of,
)
from hinoki.admin.templates import Raw, escape
from hinoki.admin.users.auth import end_cookie, session_cookie
from hinoki.admin.users.mfa import Enrollment, MfaUnavailable
from hinoki.admin.users.models import AdminPendingSession, AdminUser
from hinoki.admin.users.service import AdminAccounts, AdminUserError
from hinoki.api import API
from hinoki.errors import TooManyRequests
from hinoki.http.request import Request
from hinoki.http.response import Response
from hinoki.mfakeys import MfaKeyError

if TYPE_CHECKING:
    from hinoki.admin.core import Admin

FULL = "full"
MFA = "mfa"
ENROLL = "enroll"
SETUP_KINDS = frozenset({FULL, ENROLL})
ERRORS = (AdminUserError, TooManyRequests, MfaUnavailable, MfaKeyError)
TOO_OLD = "Sign in again to change two-factor authentication."
LOST = "Sign in to continue."


@dataclass(frozen=True, slots=True)
class Actor:
    user: AdminUser
    kind: str
    token: str
    pending: AdminPendingSession | None

    @property
    def subject(self) -> str:
        """The CSRF subject: the user once fully signed in, else this pending
        sign-in, so a token from one cannot be used for another."""
        if self.kind == FULL:
            return self.user.username
        return f"!mfa:{AdminAccounts.digest(self.token)[:32]}"


async def actor_of(admin: Admin, request: Request) -> Actor | None:
    accounts = admin.accounts
    token = session_of(admin, request)
    user = await accounts.user_for(token)
    if user is not None:
        return Actor(user, FULL, token, None)
    found = await accounts.pending_for(token)
    if found is None:
        return None
    return Actor(found[0], found[1].kind, token, found[1])


def home_of(admin: Admin, actor: Actor | None) -> Response:
    """Where a session of this kind belongs when it asks for the wrong page."""
    if actor is None:
        return redirect(admin.href("/login"))
    if actor.kind == MFA:
        return redirect(admin.href("/mfa/challenge"))
    return redirect(admin.href("/mfa"))


async def gate(
    admin: Admin, request: Request, kinds: frozenset[str], *, post: bool = False
) -> Actor | Response:
    """The session, when it is of a kind this view serves (and, for a POST, the
    CSRF token is genuine for it); otherwise the response to give."""
    actor = await actor_of(admin, request)
    if actor is None or actor.kind not in kinds:
        return home_of(admin, actor)
    if post and not admin.csrf.valid(request, actor.subject):
        return card(admin, request, actor, "Two-factor authentication", EXPIRED, 403)
    return actor


def explain(error: Exception) -> tuple[str, int]:
    """The message and status for an error these pages report."""
    if isinstance(error, TooManyRequests):
        return f"Too many attempts. Try again in {error.retry_after} seconds.", 429
    if isinstance(error, MfaUnavailable | MfaKeyError):
        return str(error), 503
    return str(error), 422


def note(text: str) -> Raw:
    return Raw(f"<p>{escape(text)}</p>")


def card(
    admin: Admin,
    request: Request,
    actor: Actor,
    title: str,
    problem: str,
    status: int,
) -> Response:
    """A page that only reports a problem, with a way back."""
    return page(
        admin,
        request,
        actor.subject,
        title=title,
        action=admin.href("/mfa/logout"),
        fields=[],
        submit="Sign out",
        problem=problem,
        status=status,
    )


def sign_out_button(admin: Admin) -> str:
    """Sign-out from inside the one form of a card: the same fields and CSRF token,
    posted to ``/mfa/logout``."""
    return (
        f'<button class="hn-btn" type="submit" formnovalidate '
        f'formaction="{escape(admin.href("/mfa/logout"))}">Sign out</button>'
    )


# -- pages ---------------------------------------------------------------------


async def status_page(
    admin: Admin,
    request: Request,
    actor: Actor,
    problem: str = "",
    status: int = 200,
) -> Response:
    mfa = admin.accounts.mfa
    if actor.kind == FULL and await mfa.enabled(actor.user):
        left = await mfa.remaining(actor.user)
        return page(
            admin,
            request,
            actor.subject,
            title="Turn off two-factor authentication",
            action=admin.href("/mfa/disable"),
            fields=[
                note(
                    f"Two-factor authentication is on; {left} recovery "
                    f"code{'s' if left != 1 else ''} left."
                ),
                field(admin, "password", "Password", "password", "current-password"),
                field(
                    admin,
                    "code",
                    "Authenticator code",
                    "text",
                    "one-time-code",
                    required=False,
                ),
                field(
                    admin,
                    "recovery",
                    "or a recovery code",
                    "text",
                    "off",
                    required=False,
                ),
            ],
            submit="Turn off",
            problem=problem,
            links=f'<a class="hn-btn" href="{escape(admin.href())}">Cancel</a>',
            status=status,
        )
    return enroll_page(admin, request, actor, problem, status)


def enroll_page(
    admin: Admin,
    request: Request,
    actor: Actor,
    problem: str = "",
    status: int = 200,
) -> Response:
    # A full session older than ``mfa_recent_minutes`` cannot set the factor up and
    # the admin sends it back here, so it needs a sign-out, not a "Cancel".
    required = actor.kind == ENROLL or admin.accounts.settings.mfa_required
    intro = (
        "This admin requires two-factor authentication. Set it up to continue."
        if required
        else "Two-factor authentication is off. Confirm your password to set it up."
    )
    return page(
        admin,
        request,
        actor.subject,
        title="Set up two-factor authentication",
        action=admin.href("/mfa/enroll"),
        fields=[
            note(intro),
            field(admin, "password", "Password", "password", "current-password"),
        ],
        submit="Continue",
        problem=problem,
        links=sign_out_button(admin)
        if required
        else f'<a class="hn-btn" href="{escape(admin.href())}">Cancel</a>',
        status=status,
    )


def setup_page(
    admin: Admin,
    request: Request,
    actor: Actor,
    enrollment: Enrollment | None = None,
    problem: str = "",
    status: int = 200,
) -> Response:
    """The secret and URI (shown this once) and the form that confirms the first
    code. After a wrong code only the form is shown again."""
    fields: list[Raw] = []
    if enrollment is not None:
        fields += [
            note(
                "Add this account to an authenticator app: enter the key, or open "
                "the link on the device that has the app. It is shown only once."
            ),
            Raw(
                f"<p>Key: <code>{escape(enrollment.secret)}</code></p>"
                f"<p>Link: <code>{escape(enrollment.uri)}</code></p>"
            ),
        ]
    fields.append(field(admin, "code", "Code from the app", "text", "one-time-code"))
    return page(
        admin,
        request,
        actor.subject,
        title="Confirm two-factor authentication",
        action=admin.href("/mfa/confirm"),
        fields=fields,
        submit="Confirm",
        problem=problem,
        links=f'<a class="hn-btn" href="{escape(admin.href("/mfa"))}">Start again</a>',
        status=status,
    )


def codes_page(
    admin: Admin,
    request: Request,
    user: AdminUser,
    codes: list[str],
    cookies: tuple[tuple[str, str], ...],
) -> Response:
    items = "".join(f"<li><code>{escape(code)}</code></li>" for code in codes)
    return page(
        admin,
        request,
        user.username,
        title="Recovery codes",
        action=admin.href("/mfa/done"),
        fields=[
            note(
                "Two-factor authentication is on and your other sessions ended. "
                "Keep these single-use recovery codes somewhere safe: each signs "
                "you in once if you lose the device. They are shown only once."
            ),
            Raw(f"<ul>{items}</ul>"),
        ],
        submit="I have saved these codes",
        cookies=cookies,
    )


def challenge_page(
    admin: Admin,
    request: Request,
    actor: Actor,
    *,
    recovery: bool = False,
    problem: str = "",
    status: int = 200,
) -> Response:
    other = "" if recovery else "?method=recovery"
    return page(
        admin,
        request,
        actor.subject,
        title="Two-factor authentication",
        action=admin.href("/mfa/recover" if recovery else "/mfa/challenge"),
        fields=[
            field(
                admin,
                "recovery" if recovery else "code",
                "Recovery code" if recovery else "Authenticator code",
                "text",
                "off" if recovery else "one-time-code",
            )
        ],
        submit="Verify",
        problem=problem,
        links=(
            f'<a class="hn-btn" href="{escape(admin.href("/mfa/challenge" + other))}">'
            f"{'Use an authenticator code' if recovery else 'Use a recovery code'}</a>"
            + sign_out_button(admin)
        ),
        status=status,
    )


# -- views ---------------------------------------------------------------------


async def mfa_form(self: API, request: Request) -> Response:
    admin: Admin = self.admin  # type: ignore[attr-defined]
    actor = await gate(admin, request, SETUP_KINDS)
    if isinstance(actor, Response):
        return actor
    return await status_page(admin, request, actor)


async def require_recent(admin: Admin, actor: Actor) -> None:
    """Changing the factor needs a sign-in from the last few minutes (a pending
    sign-in is that by construction)."""
    if actor.kind != FULL:
        return
    age = await admin.accounts.session_age(actor.token)
    limit = timedelta(minutes=admin.accounts.settings.mfa_recent_minutes)
    if age is None or age > limit:
        raise AdminUserError(TOO_OLD)


async def mfa_enroll(self: API, request: Request) -> Response:
    admin: Admin = self.admin  # type: ignore[attr-defined]
    actor = await gate(admin, request, SETUP_KINDS, post=True)
    if isinstance(actor, Response):
        return actor
    password = request.POST.get("password", "")[:MAX_SECRET]
    try:
        await require_recent(admin, actor)
        enrollment = await admin.accounts.mfa.begin_enrollment(
            actor.user, password, admin.site
        )
    except ERRORS as error:
        return await status_page(admin, request, actor, *explain(error))
    return setup_page(admin, request, actor, enrollment)


async def mfa_confirm(self: API, request: Request) -> Response:
    admin: Admin = self.admin  # type: ignore[attr-defined]
    actor = await gate(admin, request, SETUP_KINDS, post=True)
    if isinstance(actor, Response):
        return actor
    accounts = admin.accounts
    code = request.POST.get("code", "")[:MAX_NAME]
    try:
        result = await accounts.mfa.confirm(
            actor.user,
            code,
            keep=actor.token if actor.kind == FULL else None,
            pending=actor.pending,
            user_agent=request.headers.get("user-agent", ""),
        )
    except ERRORS as error:
        return setup_page(admin, request, actor, None, *explain(error))
    cookies: tuple[tuple[str, str], ...] = ()
    if result.token is not None:
        cookies = (
            session_cookie(
                result.token,
                admin.base,
                hours=accounts.settings.session_hours,
                secure=secure(admin, request),
                name=admin.session_cookie,
            ),
        )
    return codes_page(admin, request, actor.user, result.codes, cookies)


async def mfa_done(self: API, request: Request) -> Response:
    admin: Admin = self.admin  # type: ignore[attr-defined]
    actor = await gate(admin, request, frozenset({FULL}), post=True)
    return actor if isinstance(actor, Response) else redirect(admin.href())


async def mfa_disable(self: API, request: Request) -> Response:
    admin: Admin = self.admin  # type: ignore[attr-defined]
    actor = await gate(admin, request, frozenset({FULL}), post=True)
    if isinstance(actor, Response):
        return actor
    given = request.POST
    try:
        await require_recent(admin, actor)
        await admin.accounts.mfa.disable(
            actor.user,
            given.get("password", "")[:MAX_SECRET],
            code=given.get("code", "")[:MAX_NAME],
            recovery=given.get("recovery", "")[:MAX_NAME],
        )
    except ERRORS as error:
        return await status_page(admin, request, actor, *explain(error))
    return redirect(
        admin.href("/login"),
        end_cookie(
            admin.base, secure=secure(admin, request), name=admin.session_cookie
        ),
    )


async def mfa_challenge_form(self: API, request: Request) -> Response:
    admin: Admin = self.admin  # type: ignore[attr-defined]
    actor = await gate(admin, request, frozenset({MFA}))
    if isinstance(actor, Response):
        return actor
    return challenge_page(
        admin, request, actor, recovery=request.GET.get("method", "") == "recovery"
    )


async def finish(admin: Admin, request: Request, *, recovery: bool) -> Response:
    actor = await gate(admin, request, frozenset({MFA}), post=True)
    if isinstance(actor, Response):
        return actor
    pending = actor.pending
    if pending is None:
        return home_of(admin, None)
    mfa = admin.accounts.mfa
    complete = mfa.complete_recovery if recovery else mfa.complete_totp
    given = request.POST.get("recovery" if recovery else "code", "")[:MAX_NAME]
    try:
        token = await complete(
            pending, actor.user, given, request.headers.get("user-agent", "")
        )
    except ERRORS as error:
        message, status = explain(error)
        return challenge_page(
            admin, request, actor, recovery=recovery, problem=message, status=status
        )
    cookie = session_cookie(
        token,
        admin.base,
        hours=admin.accounts.settings.session_hours,
        secure=secure(admin, request),
        name=admin.session_cookie,
    )
    return redirect(admin.href(), cookie)


async def mfa_challenge_submit(self: API, request: Request) -> Response:
    return await finish(self.admin, request, recovery=False)  # type: ignore[attr-defined]


async def mfa_recover_submit(self: API, request: Request) -> Response:
    return await finish(self.admin, request, recovery=True)  # type: ignore[attr-defined]


async def mfa_logout(self: API, request: Request) -> Response:
    admin: Admin = self.admin  # type: ignore[attr-defined]
    actor = await gate(admin, request, frozenset({FULL, MFA, ENROLL}), post=True)
    if isinstance(actor, Response):
        return actor
    await admin.accounts.close_session(actor.token)
    return redirect(
        admin.href("/login"),
        end_cookie(
            admin.base, secure=secure(admin, request), name=admin.session_cookie
        ),
    )


MFA_VIEW_FUNCTIONS: dict[str, Any] = {
    "mfa_form": mfa_form,
    "mfa_enroll": mfa_enroll,
    "mfa_confirm": mfa_confirm,
    "mfa_done": mfa_done,
    "mfa_disable": mfa_disable,
    "mfa_challenge_form": mfa_challenge_form,
    "mfa_challenge_submit": mfa_challenge_submit,
    "mfa_recover_submit": mfa_recover_submit,
    "mfa_logout": mfa_logout,
}
