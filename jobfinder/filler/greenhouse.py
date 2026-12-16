"""Greenhouse steps before the generic fill.

Findings: - "Autofill my application" sits at the top of the form on boards whose employer turned on MyGreenhouse
Quick Apply. It opens my.greenhouse.io in a new tab; sign-in is an emailed 8-digit code (or Google/Apple/LinkedIn).
It fills name, email, phone, resume, location, education, employment, links and the US EEO answers, and never
overwrites a field already answered. - When the browser is already signed in to MyGreenhouse, the form also fills
itself once you click into a basic field, even with no button. - MyGreenhouse's user agreement forbids "automated
means, including spiders, robots, crawlers"."""
from __future__ import annotations

BUTTON = "div.application--header--autofill-with-greenhouse button, div.autofill_button button"
# Set once a batch finds MyGreenhouse signed out: the later postings of the run
# skip the button (about ten seconds each) and fill from the answer bank.
AUTOFILL_UNAVAILABLE = False
FIRST = "#first_name, input[name=first_name]"


def _filled(page) -> bool:
    try:
        return bool(page.locator(FIRST).first.input_value(timeout=1000))
    except Exception:  # noqa: BLE001
        return False


def before_fill(page, store, profile, wait=None, log=print) -> None:
    global AUTOFILL_UNAVAILABLE
    from ..answers import get
    try:
        page.locator(FIRST).first.click(timeout=3000)      # lets a signed-in MyGreenhouse autofill run
    except Exception:  # noqa: BLE001
        return
    page.wait_for_timeout(2500)
    if _filled(page):
        log("   Greenhouse filled the form from your MyGreenhouse profile")
        return
    if not get(profile, "filler.greenhouse_autofill_button"):
        return
    if AUTOFILL_UNAVAILABLE and not wait:
        return
    btn = page.locator(BUTTON).first
    try:
        if not btn.is_visible(timeout=1500):
            return
    except Exception:  # noqa: BLE001
        return
    with page.context.expect_page(timeout=15000) as new_tab:
        btn.click()
    tab = new_tab.value
    tab.wait_for_load_state("domcontentloaded")
    tab.wait_for_timeout(2000)
    if tab.locator('input[type=email], fieldset[data-provides="login-security-code"]').count():
        if not wait:
            # A batch never waits for MyGreenhouse: the form is filled from the answer bank instead.
            AUTOFILL_UNAVAILABLE = True
            log("   MyGreenhouse is not signed in; filling from the answer bank instead")
            tab.close()
            page.bring_to_front()
            return
        tab.bring_to_front()
        wait("Sign in to MyGreenhouse in the new tab (once; the bot's Chrome keeps you signed in).")
    for _ in range(40):                                    # the form fills itself when MyGreenhouse answers
        if _filled(page):
            log("   Greenhouse autofill filled the form")
            break
        page.wait_for_timeout(1500)
    page.bring_to_front()


# The outcomes that mean Submit was reached: the code step comes only at Submit, so a posting that stopped earlier
# (questions, a failure) says nothing about whether this employer asks for it.
REACHED_SUBMIT = ("submitted", "human_check", "unconfirmed")


def code_asks(store) -> list[dict]:
    """Per employer, how often Greenhouse asked for its emailed security code at Submit."""
    from .run import platform_of
    try:
        rows = store.db.execute("SELECT f.outcome, f.at, f.url, j.url AS job_url, j.company FROM fill_runs f "
                                "JOIN jobs j ON j.id = f.job_id").fetchall()
    except Exception:  # noqa: BLE001 - no fill_runs table yet: nothing to count
        return []
    per: dict[str, dict] = {}
    for r in rows:
        if "greenhouse" not in (platform_of(r["url"] or ""), platform_of(r["job_url"] or "")):
            continue
        if r["outcome"] not in REACHED_SUBMIT:
            continue
        d = per.setdefault(r["company"] or "?", {"company": r["company"] or "?", "reached": 0, "asked": 0,
                                                  "submitted": 0, "last_asked": None})
        d["reached"] += 1
        if r["outcome"] == "human_check":
            d["asked"] += 1
            d["last_asked"] = max(d["last_asked"] or 0, int(r["at"] or 0)) or None
        elif r["outcome"] == "submitted":
            d["submitted"] += 1
    out = list(per.values())
    for d in out:
        d["rate"] = round(d["asked"] / d["reached"], 2) if d["reached"] else 0.0
    return sorted(out, key=lambda d: (-d["asked"], -d["rate"], d["company"]))


def application_email(messages, company, since):
    """Match only metadata. Do not print or persist mailbox contents."""
    from email.utils import parseaddr
    if not company or not company.strip():
        return False
    expected = f"Security code for your application to {company.strip()}".casefold()
    return any((m.received_at or 0) >= since
               and parseaddr(m.from_addr or "")[1].casefold() == "no-reply@us.greenhouse-mail.io"
               and (m.subject or "").strip().casefold() == expected for m in messages)


def email_notice(company, since):
    from . import signin
    try:
        messages = signin._recent_messages("no-reply@us.greenhouse-mail.io", since)
        if application_email(messages, company, since):
            return "Greenhouse verification email received. Enter the code at the bottom of the application."
    except Exception:
        pass
    return "Check your inbox for the Greenhouse security email for this employer."


def entered_by_owner(page):
    """Only continue after all eight boxes were filled in the attended tab."""
    from urllib.parse import urlparse
    if urlparse(page.url).hostname not in ("job-boards.greenhouse.io", "boards.greenhouse.io"):
        return False
    return page.evaluate("""() => {
        const boxes = document.querySelectorAll('fieldset#email-verification input[id^="security-input-"]');
        return boxes.length === 8 && [...boxes].every(b => b.value.length === 1 && b.offsetWidth && !b.disabled);
    }""")
