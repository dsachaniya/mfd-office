"""Account emails: invite, password reset, verify an email address, confirm a new one, and the
notice to the old address when an email is changed. Each returns (subject, html, text) in the
firm's own look (the platform's for the platform owner, who has no firm).

The link is the only secret in these emails; nothing else in them would let anyone in.
"""

from __future__ import annotations

from datetime import datetime

from . import esc, wrap_html

ROLE_WORDS = {"partner": "a partner", "staff": "a member of the team", "rm": "a relationship manager",
              "subbroker": "a sub-broker", "client": "an investor", "owner": "the platform owner"}


def _name(firm, platform_name: str) -> str:
    return getattr(firm, "name", None) or platform_name


def _button(url: str, label: str, colour: str) -> str:
    return (
        f'<p style="margin:22px 0;"><a href="{esc(url)}" style="display:inline-block;background:{esc(colour)};color:#ffffff;'
        f'text-decoration:none;font-weight:600;padding:12px 22px;border-radius:8px;">{esc(label)}</a></p>'
        f'<p style="margin:0 0 14px;font-size:13px;color:#6b7280;">If the button does not work, copy this link into your browser:<br>'
        f'<a href="{esc(url)}" style="color:#6b7280;word-break:break-all;">{esc(url)}</a></p>'
    )


def _colour(firm) -> str:
    from . import _brand

    return _brand(firm)


def _para(text: str) -> str:
    return f'<p style="margin:0 0 14px;">{text}</p>'


def _lasts(hours: float) -> str:
    if hours < 1:
        minutes = round(hours * 60)
        return f"{minutes} minutes"
    if hours < 48:
        h = round(hours)
        return f"{h} hour{'s' if h != 1 else ''}"
    d = round(hours / 24)
    return f"{d} day{'s' if d != 1 else ''}"


def _render(firm, subject: str, paragraphs_html: list[str], button: tuple[str, str] | None, text_lines: list[str],
            preheader: str, platform_name: str) -> tuple[str, str, str]:
    content = "\n".join(paragraphs_html[:1])
    if button:
        content += "\n" + _button(button[0], button[1], _colour(firm))
    content += "\n" + "\n".join(paragraphs_html[1:])
    html, text = wrap_html(firm, subject, content, "\n\n".join(text_lines), category="transactional",
                           preheader=preheader, platform_name=platform_name)
    return subject, html, text


def invite(firm, user, inviter, url: str, expires_at: datetime, *, platform_name: str = "MFD Office") -> tuple[str, str, str]:
    """An invitation to a new login: the person chooses their own password from the link."""
    org = _name(firm, platform_name)
    who = getattr(inviter, "name", None)
    what = ROLE_WORDS.get(user.role, "a user")
    hours = max((expires_at - datetime.now(expires_at.tzinfo)).total_seconds() / 3600, 0)
    lasts = _lasts(hours)
    if user.role == "client":
        intro = f"{org} has made you a login to see all your investments in one place."
        subject = f"Your login to see your investments with {org}"
    else:
        intro = f"{who or org} has invited you to sign in to {org} as {what}."
        subject = f"You are invited to {org}"
    paragraphs = [
        _para(f"Hello {esc(user.name)},") + _para(esc(intro)) + _para("Choose your own password to start. Nobody else will know it."),
        _para(f"This link works once and lasts {lasts}. If it runs out, ask {esc(org)} to send a new one."),
        _para("You can also turn on two-step verification while you are there, so a code from your phone is needed as well as your password."),
        _para("If you were not expecting this email, you can ignore it."),
    ]
    text = [
        f"Hello {user.name},", intro,
        f"Choose your own password to start: {url}",
        f"This link works once and lasts {lasts}. If it runs out, ask {org} to send a new one.",
        "If you were not expecting this email, you can ignore it.",
    ]
    return _render(firm, subject, paragraphs, (url, "Choose my password"), text, f"Choose your password for {org}", platform_name)


def reset(firm, user, url: str, minutes: int, *, by_office: bool = False, platform_name: str = "MFD Office") -> tuple[str, str, str]:
    org = _name(firm, platform_name)
    subject = f"Set a new password for {org}"
    if by_office:
        why = f"{org} has reset your password. You have been signed out everywhere, and your old password no longer works."
    else:
        why = f"Someone (we hope you) asked to set a new password for your {org} login."
    lasts = _lasts(minutes / 60)
    paragraphs = [
        _para(f"Hello {esc(user.name)},") + _para(esc(why)),
        _para(f"The link works once and lasts {lasts}. Setting a new password signs you out on every device."),
        _para("If you did not ask for this, you can ignore this email; your password stays as it is."
              if not by_office else f"If you did not expect this, contact {esc(org)}."),
    ]
    text = [
        f"Hello {user.name},", why, f"Choose a new password: {url}",
        f"The link works once and lasts {lasts}. Setting a new password signs you out on every device.",
        "If you did not ask for this, you can ignore this email; your password stays as it is."
        if not by_office else f"If you did not expect this, contact {org}.",
    ]
    return _render(firm, subject, paragraphs, (url, "Choose a new password"), text, "Choose a new password", platform_name)


def verify(firm, user, url: str, hours: int, *, new_address: bool = False, platform_name: str = "MFD Office") -> tuple[str, str, str]:
    org = _name(firm, platform_name)
    if new_address:
        subject = f"Confirm your new email address for {org}"
        why = f"You asked to sign in to {org} with this email address from now on. Confirm it is yours to make the change."
        label = "Confirm this address"
    else:
        subject = f"Confirm your email address for {org}"
        why = f"Confirm this is your email address, so {org} can reach you and you can reset your password if you forget it."
        label = "Confirm my email"
    lasts = _lasts(hours)
    paragraphs = [
        _para(f"Hello {esc(user.name)},") + _para(esc(why)),
        _para(f"The link lasts {lasts}."),
        _para("If this was not you, ignore this email and nothing will change."),
    ]
    text = [f"Hello {user.name},", why, f"{label}: {url}", f"The link lasts {lasts}.",
            "If this was not you, ignore this email and nothing will change."]
    return _render(firm, subject, paragraphs, (url, label), text, label, platform_name)


def email_change_notice(firm, user, new_email: str, *, platform_name: str = "MFD Office") -> tuple[str, str, str]:
    """To the old address: someone asked to move this login to another address."""
    org = _name(firm, platform_name)
    subject = f"Your {org} sign-in email is being changed"
    line = (f"Someone signed in as you asked to change your {org} sign-in email to {new_email}. "
            "The change happens only when the link sent to that address is opened.")
    advice = f"If this was not you, change your password now and tell {org}."
    paragraphs = [_para(f"Hello {esc(user.name)},") + _para(esc(line)) + _para(esc(advice))]
    text = [f"Hello {user.name},", line, advice]
    return _render(firm, subject, paragraphs, None, text, "Your sign-in email is being changed", platform_name)


def password_changed(firm, user, *, platform_name: str = "MFD Office") -> tuple[str, str, str]:
    """After a reset link was used: a heads-up in case it was not them."""
    org = _name(firm, platform_name)
    subject = f"Your {org} password was changed"
    line = f"The password for your {org} login was just changed, and every device that was signed in has been signed out."
    advice = f"If this was not you, use Forgot password on the sign-in page at once and tell {org}."
    paragraphs = [_para(f"Hello {esc(user.name)},") + _para(esc(line)) + _para(esc(advice))]
    text = [f"Hello {user.name},", line, advice]
    return _render(firm, subject, paragraphs, None, text, "Your password was changed", platform_name)
