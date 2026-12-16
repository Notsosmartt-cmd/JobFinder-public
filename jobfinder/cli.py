"""python -m jobfinder <poll|brief|stats|sources>"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import config, settings
from .collectors import ats, enrich, extra, feeds, jobspy_sweep, trackers, workday, yc
from .render import brief as brief_render
from .render import gaps as gaps_render
from .render import tracker as tracker_render
from .score import rescore_all, rescore_ids
from .store import Store
from .tag import tag_all
from . import llm as llm_mod
from . import availability, stale
from . import watches as watch_mod

ATS_PLATFORMS = ["greenhouse", "ashby", "lever"]
# Derived from the collectors themselves. A hand-kept list here meant a new platform was registered, tested and still
# silently skipped by every poll, because nobody added it to this line.
ALL_PLATFORMS = (ATS_PLATFORMS + ["workday"]
                 + [p for p in extra.HANDLERS if p not in ATS_PLATFORMS])


def cmd_poll(args) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    store = Store(args.db)
    first_time = not store.is_seeded

    platforms = args.platforms.split(",") if args.platforms else ALL_PLATFORMS
    tiers = args.tiers.split(",") if args.tiers else None
    companies = config.companies(platforms=platforms, tiers=tiers)
    companies = workday.stalest_first(companies, store)
    if not companies and args.no_trackers:
        print("No matching companies in sources.yaml.")
        return 1

    print(f"Polling {len(companies)} boards across {', '.join(platforms)} ...")
    run_id = store.start_run("poll")
    run_start = int(time.time())
    t0 = time.time()

    # Postings that went quiet on sources that cannot report closures: ask
    # their job sites while the collectors run (network only, so it overlaps).
    check_stale = not first_time and not getattr(args, "no_stale", False)
    stale_rows = stale.candidates(store, run_start) if check_stale else []
    # The mailbox is a source too: LinkedIn job-alert emails carry postings that reach no other collector. Rules only
    # (no AI) so a scan stays fast; the Mail tab's own scan is where the AI classifier runs. It waits on IMAP, not on
    # the boards, so it runs beside the collectors on its own connection - nothing else writes the database until the
    # upsert below.
    with ThreadPoolExecutor(max_workers=2) as side:
        asking = side.submit(stale.check_detail, stale_rows)
        mailing = None if args.no_mail else side.submit(_poll_mail_alone, args.db)
        jobs, errors, counts, complete = _collect_all(args, companies)
        stale_answers = asking.result()
        mail_note, mail_errors = mailing.result() if mailing else ("", [])
    errors += mail_errors

    new, updated = store.upsert(jobs)
    # Adzuna's links lead to other job boards: its postings are folded into the employer's own rows, and its other
    # companies become board-discovery leads.
    from . import adzuna as _adzuna
    routed = _adzuna.route(store)
    if routed.get("merged") or routed.get("leads") or routed.get("error"):
        print(f"Adzuna: {routed}")

    closed = 0
    if not first_time:
        # only prune boards that answered
        closed = store.close_missing_many(
            sorted(src for src in complete if counts.get(src)), run_start)

    stale_note = ""
    if check_stale:
        applied = stale.apply(store, stale_answers, run_start)
        s_closed, s_live, s_unknown = applied
        w_closed = stale.close_by_window(store)
        closed += s_closed + w_closed
        stale_note = (f"  stale: {len(stale_answers)} asked - {s_closed} closed, {applied.suspect} may be closed (first "
                      f"strike), {s_live} still up" + (f", {s_unknown} no answer" if s_unknown else "")
                      + f"  |  {w_closed} closed after {stale.WINDOW_DAYS} days unseen")
        # The postings Apply today and the bot reach first are asked about too (availability.py), after the scan
        # has written its results; the scan's own run is not "a scan in progress" for this.
        priority = availability.run_priority(store, run_start, log=lambda m: None, ignore_poll=True)
        if not priority.get("skipped"):
            closed += priority["closed"]
            stale_note += ("\n  priority: " + f"{priority['asked']} asked - {priority['live']} up, {priority['suspect']} "
                           f"may be closed, {priority['closed']} closed, {priority['unknown']} no answer")

    # A company registered after its postings arrived through a tracker or a
    # feed still has those rows filed under the generalist default tier;
    # give them the registry's tiers before scoring.
    retiered = store.adopt_registry_tiers(config.tier_entries())
    n_scored = rescore_all(store)

    # Workday's board endpoint has no JD, so high-scoring rows get theirs fetched per requisition - otherwise the
    # mirror table is blank for exactly the employers that matter most here. Rescore the rows that got one, since a
    # retrieved JD can reveal a knockout. Only those: a second full pass re-scored all ~98,000 open rows to pick up
    # ~130 new JDs.
    n_enriched = 0
    if not args.no_enrich:
        fetched: list[str] = []
        n_enriched = enrich.enrich_all(store, changed=fetched)
        if fetched:
            rescore_ids(store, fetched)

    # Optional LLM pass. Off unless --llm: scoring stays deterministic for every
    # scheduled run, and a model that is not running must never break a poll.
    llm_note = ""
    if getattr(args, "llm", False):
        model = args.llm_model or llm_mod.pick_model()
        if not model:
            errors.append("LLM requested but LM Studio is not reachable at "
                          f"{llm_mod.DEFAULT_URL} - scored deterministically")
        else:
            print(f"\nClassifying with {model} ...")
            stats = llm_mod.classify_batch(
                store, model, min_score=args.llm_min_score, cap=args.llm_cap,
                progress=lambda i, n: print(f"  {i}/{n}", flush=True))
            rescore_all(store, verdicts=llm_mod.verdicts_for(store, model))
            llm_note = (f"  LLM {stats['classified']}/{stats['considered']} "
                        f"classified in {stats['seconds']}s "
                        f"({stats['failed']} unparseable) via {model}")
            if stats["failed"] > stats["classified"]:
                errors.append(f"LLM: {stats['failed']} unparseable replies from "
                              f"{model} - verdicts were discarded, not guessed")

    n_tagged = tag_all(store)
    store.finish_run(run_id, len(jobs), new, closed, errors)

    if first_time or args.seed:
        store.set_meta("seeded_at", run_start)
        print("\nSeeded. Day one's postings are marked as pre-existing inventory,")
        print("so tomorrow's brief will show genuinely new reqs only.")

    print(f"\n{len(jobs)} postings from {len(counts)} boards in {time.time()-t0:.1f}s")
    print(f"  {new} new  |  {updated} refreshed  |  {closed} closed  |  {n_scored} scored"
          + (f"  |  {retiered} re-tiered to a registered company" if retiered else ""))
    print(f"  {n_enriched} JDs fetched  |  {n_tagged} tagged against the fact base")
    if stale_note:
        print(stale_note)
    if mail_note:
        print(mail_note)
    if llm_note:
        print(llm_note)

    if args.verbose:
        for src, n in sorted(counts.items(), key=lambda kv: -kv[1]):
            print(f"    {n:5d}  {src}")

    # Always render. This is a second of SQL and three file writes, and a poll
    # whose results are not written down is a poll you have to remember to
    # finish - which is exactly the kind of step that gets skipped.
    brief_render.render(store, getattr(args, "out", "daily_brief.md"))
    gaps_render.render(store, "gaps.md")
    print(f"  {tracker_render.render(store)}")

    if errors:
        label = "note" if all(_is_expected(e) for e in errors) else "source problem"
        print(f"\n{len(errors)} {label}(s):")
        for e in errors:
            print(f"  ! {e}")
    return 0


def _collect_all(args, companies: list[dict]) -> tuple[list, list, dict, set]:
    """Run every collector at once and merge them in a fixed order.

    They talk to different hosts and spend their time waiting on the network, so running them one after another made
    the scan the SUM of their times instead of the slowest one. The merge order is the old call order, so when two
    sources carry the same posting the one that keeps it is unchanged."""
    def whole(collect):
        """For a collector whose every board is complete."""
        def run():
            found, errs, cnts = collect()
            return found, errs, cnts, set(cnts)
        return run

    def partial(collect):
        """For a collector that cannot see closures."""
        def run():
            found, errs, cnts = collect()
            return found, errs, cnts, set()
        return run

    tasks = [
        whole(lambda: ats.collect(companies)),
        lambda: workday.collect(companies),
        lambda: extra.collect(companies),
    ]
    # Read the registry here, on this thread, rather than inside the workers.
    if not args.no_trackers:
        registry = config.companies()
        tasks.append(partial(lambda: trackers.collect(registry)))
    if not args.no_yc:
        tasks.append(partial(yc.collect))
    if not args.no_feeds:
        fd = [f for f in (config.load().get("feeds") or [])
              if "hn" not in f["name"].lower()]   # HN has its own collector
        tasks.append(partial(lambda: feeds.collect(fd)))
    # Opt-in: JobSpy is slow (it fetches LinkedIn descriptions one at a time)
    # and rate-limited, so it does not belong in a 6-hourly poll. Run it once
    # a day with --jobspy.
    if args.jobspy:
        searches = jobspy_sweep.searches_from_config(config.load())
        tasks.append(partial(lambda: jobspy_sweep.collect(searches=searches)))

    jobs, errors, counts, complete = [], [], {}, set()
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = [pool.submit(t) for t in tasks]
        for fut in futures:                    # submission order, not finish order
            found, errs, cnts, done = fut.result()
            jobs += found
            errors += errs
            counts.update(cnts)
            complete |= done
    return jobs, errors, counts, complete


def _poll_mail_alone(db_path: str) -> tuple[str, list]:
    """_poll_mail on its own connection, for running on a worker thread.
    Returns (note, errors)."""
    errors: list = []
    try:
        mail_store = Store(db_path)
    except Exception as exc:  # noqa: BLE001 - the mailbox must not break a poll
        return "", [f"Mail scan failed: {type(exc).__name__}: {exc}"]
    try:
        return _poll_mail(mail_store, errors), errors
    finally:
        mail_store.db.close()


def _poll_mail(store, errors: list) -> str:
    """Incremental mail scan inside a poll. Never fails the poll: a missing
    credential is an expected note, anything else is reported and skipped."""
    from . import mail as mail_mod
    if not mail_mod.credentials():
        errors.append("Mail skipped: set up mail.local.yaml (or "
                      "JOBFINDER_YAHOO_EMAIL / JOBFINDER_YAHOO_APP_PASSWORD) "
                      "to read LinkedIn job alerts and application emails")
        return ""
    print("\nScanning mail for application updates and LinkedIn job alerts ...",
          flush=True)
    try:
        res = mail_mod.scan_with_spam(store, status=lambda m: print(f"  {m}", flush=True)
                                      if m.startswith(("LinkedIn alerts", "Reading job cards",
                                                       "Stopping at")) else None)
    except Exception as exc:  # noqa: BLE001 - the mailbox must not break a poll
        errors.append(f"Mail scan failed: {type(exc).__name__}: {exc}")
        return ""
    if res.get("spam_error"):
        errors.append(f"Spam folder not read: {res['spam_error']}")
    a = res.get("alerts") or {}
    try:   # account mail just archived feeds the record of sites with accounts
        from . import accounts
        accounts.seed(store)
        from . import applications   # "application received" mail marks its posting applied
        applications.relink_from_mail(store)
        if applications.sync_from_mail(store):
            from .filler import run as _run      # a confirmation email: close that application's tab
            _run.tidy_if_open(store, log=lambda *a: None)
    except Exception as exc:  # noqa: BLE001 - bookkeeping must not break a poll
        errors.append(f"Account record not refreshed: {type(exc).__name__}: {exc}")
    spam = res.get("spam") or {}
    _after_mail(store, errors, res["archived"] + spam.get("archived", 0))
    return (f"  mail: {res['fetched'] + spam.get('fetched', 0)} message(s) read, "
            f"{res['archived'] + spam.get('archived', 0)} newly "
            f"archived  |  LinkedIn alerts: {a.get('cards', 0)} card(s), "
            f"{a.get('new', 0)} new posting(s)")


def _after_mail(store, errors: list, new_mail: int) -> None:
    """After a scan or a re-check: the text and links of mail to act on, the "Possibly missed" list when mail arrived,
    and the desktop notices owed."""
    from . import mail as mail_mod
    try:
        mail_mod.refresh_action_content(store, status=lambda m: print(f"  {m}", flush=True))
    except Exception as exc:  # noqa: BLE001 - links can be fetched next time
        errors.append(f"Email links not fetched: {type(exc).__name__}: {exc}")
    if new_mail:
        try:
            from . import second_opinion
            second_opinion.refresh(store, status=lambda m: print(f"  {m}", flush=True))
        except Exception as exc:  # noqa: BLE001 - a list to look at must not break a scan
            errors.append(f"Possibly-missed list not refreshed: {type(exc).__name__}: {exc}")
    _mail_notices(store, errors)


def _mail_notices(store, errors: list) -> None:
    """Desktop notices owed after a scan: interviews, offers and follow-ups, and assessment invites or deadlines within
    48 hours."""
    try:
        from . import assessments
        from . import mail as mail_mod
        for n in mail_mod.send_notices(store) + assessments.send_notices(store):
            print(f"  notice: {n['title']}", flush=True)
    except Exception as exc:  # noqa: BLE001 - a notice must not break a poll
        errors.append(f"Mail notice not sent: {type(exc).__name__}: {exc}")


def _is_expected(err: str) -> bool:
    """USAJOBS and Adzuna announce themselves when they have no API key. That
    is the designed behaviour, not a problem, and calling it one trains you to
    ignore the line that will one day say an ATS migrated."""
    return "skipped: set" in err


def cmd_brief(args) -> int:
    store = Store(args.db)
    rescore_all(store)
    text = brief_render.render(store, args.out)
    gaps_render.render(store, "gaps.md")
    note = tracker_render.render(store)
    print(text if args.print else f"Wrote {args.out}, gaps.md, {note}")
    return 0


def cmd_gaps(args) -> int:
    store = Store(args.db)
    text = gaps_render.render(store, args.out, min_score=args.min_score)
    print(text if args.print else f"Wrote {args.out}")
    return 0


def cmd_market(args) -> int:
    """market.md: role families, pay, internship eligibility, what JDs ask for."""
    from .render import market as market_render
    store = Store(args.db)
    text = market_render.render(store, args.out)
    print(text if args.print else f"Wrote {args.out}")
    return 0


def cmd_tag(args) -> int:
    """Re-tag everything without polling - use after editing factbase.yaml."""
    store = Store(args.db)
    rescore_all(store)
    n = tag_all(store, force=True)
    print(f"Tagged {n} postings against factbase.yaml")
    return 0


def cmd_stale(args) -> int:
    """The whole stale backlog at once - a scan only asks about SCAN_CAP."""
    store = Store(args.db)
    now = int(time.time())
    if getattr(args, "audit", False):
        availability.audit(store, log=print)
        return 0
    if getattr(args, "priority", False):
        rows = availability.priority_rows(store, now, cap=None)
        print(f"{len(rows)} postings the owner and the bot reach first are due a question.")
        if args.dry_run:
            return 0
        availability.run_priority(store, now, ignore_poll=True)
        return 0
    rows = stale.candidates(store, now, cap=None, listed_cap=None)
    window = store.db.execute(
        f"SELECT COUNT(*) FROM jobs WHERE {stale.UNTOUCHED} AND last_seen < ? "
        "AND COALESCE(verified_at, 0) < ?",
        (now - stale.WINDOW_DAYS * stale.DAY, now - stale.RECHECK_DAYS * stale.DAY)
    ).fetchone()[0]
    print(f"{len(rows)} postings unseen for {stale.STALE_DAYS}+ days can be asked about; "
          f"{window} are past the {stale.WINDOW_DAYS}-day window before asking.")
    if args.dry_run:
        return 0
    t0 = time.time()
    answers = stale.check_detail(rows, concurrency=stale.SWEEP_CONCURRENCY)
    closed, live, unknown = stale.apply(store, answers, run_start=now, now=now)
    windowed = stale.close_by_window(store, now)
    print(f"Asked {len(answers)} in {time.time() - t0:.0f}s: {closed} gone and closed, "
          f"{live} still up, {unknown} no answer.")
    print(f"Closed {windowed} more after {stale.WINDOW_DAYS} days unseen.")
    return 0


def cmd_ban(args) -> int:
    """The banned companies (sources.yaml `banned_companies`): `ban list` names them and counts what the database still
    holds of each; `ban clean` removes it (postings, queue rows, the copies of their mail kept here)."""
    store = Store(args.db)
    banned = config.banned_names()
    print(f"{len(banned)} banned name(s): {', '.join(sorted(banned)) or 'none'}")
    held = [r for r in store.db.execute("SELECT company, COUNT(*) n FROM jobs GROUP BY company_norm, company")
            if config.is_banned(r["company"])]
    mail = 0
    if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='email_events'").fetchone():
        mail = sum(1 for r in store.db.execute("SELECT subject, from_addr, company_guess FROM email_events")
                   if config.mentions_banned(r["company_guess"], r["subject"], r["from_addr"]))
    print(f"still held: {sum(r['n'] for r in held)} posting(s), {mail} mail copie(s)")
    if getattr(args, "action", "list") == "clean":
        out = store.remove_banned()
        print("removed: " + ", ".join(f"{v} {k}" for k, v in out.items()))
    return 0


def cmd_daily(args) -> int:
    """Alias for `poll`, kept for the scheduler and for muscle memory.

    These used to differ: poll collected, daily collected and then rendered.
    Poll now always renders, so there is nothing left to distinguish them.
    """
    return cmd_poll(args)


def cmd_track(args) -> int:
    store = Store(args.db)
    if args.summary:
        print(tracker_render.summarize(store, args.out))
    else:
        print(tracker_render.render(store, args.out, min_score=args.min_score,
                                    include_backlog=args.backlog))
    return 0


def cmd_pipeline(args) -> int:
    """Submitted applications and the emails that answered them (jobfinder/pipeline.py)."""
    from . import pipeline
    store = Store(args.db)
    if args.action == "export":
        res = pipeline.export(store, ".")
        print(f"{res['applications']} applications -> {res['applications_csv']}")
        print(f"{res['unlinked']} job emails not linked to an application -> {res['unlinked_csv']}")
        print(f"{res['email_files']} email copies in {res['email_dir']}")
        return 0
    recs = pipeline.filtered(pipeline.records(store), args.how, args.days)
    if args.action == "fast":
        for line in pipeline.fast_rejection_lines(pipeline.fast_rejections(store, args.within, recs)):
            print(line)
        return 0
    if args.action == "sankey":
        print(pipeline.sankeymatic(pipeline.flows(recs, split_how=args.split)))
        print("\nPaste the lines above at https://sankeymatic.com/build/")
        return 0
    if args.by:
        rows = pipeline.breakdown(recs, args.by)
        print(f"{len(recs)} applications by {args.by} (replied = any employer email, an acknowledgement included)")
        print(f"  {'group':58} {'sent':>5} {'replied':>7} {'test':>5} {'intvw':>5} {'offer':>5} {'rej':>4} {'none':>5}")
        for g in rows:
            print(f"  {g['group'][:58]:58} {g['applications']:5} {g['replied']:7} {g['assessment']:5} "
                  f"{g['interview']:5} {g['offer']:5} {g['rejected']:4} {g['no_reply']:5}")
        return 0
    st = pipeline.stats(store)
    print(f"{st['postings_applied']} postings applied to ({st['applications']} with the "
          f"{st['by_how']['From email']['applications']} known only from email)")
    print(f"  {st['with_email']} have at least one employer email "
          f"({st['older_with_email']} of the {st['older_than_window']} older than {st['window_days']} days)")
    for how, d in st["by_how"].items():
        print(f"  {how:10} {d['with_email']:4} of {d['applications']:4} with an email")
    print(f"{st['job_emails']} job emails: {st['emails_linked']} linked to an application, "
          f"{st['emails_unlinked']} linked to nothing, {st['emails_on_unapplied_posting']} linked to a posting "
          "not marked applied")
    print(f"Median days to a rejection: {st['median_days_to_rejection']}")
    print("Outcomes: " + ", ".join(f"{k} {v}" for k, v in sorted(st["outcomes"].items(), key=lambda kv: -kv[1])))
    return 0


def cmd_watches(args) -> int:
    from .collectors import watch as watch_col
    store = Store(args.db)
    only = args.only.split(",") if args.only else None

    if args.action == "plan":
        for t in watch_mod.targets():
            how = "browser" if t["needs_browser"] else "http   "
            print(f"  {how}  {t['name'][:26]:28s} {t['url']}")
        if not watch_col.playwright_available():
            print("\nPlaywright is not installed, so the browser targets will")
            print("report needs_browser. Install it (no Docker required):")
            print("  pip install playwright")
            print("  python -m playwright install chromium")
        return 0

    if args.action == "check":
        n = len(only) if only else len(watch_mod.targets())
        print(f"Checking {n} portal(s)...\n")
        results, new_jobs = watch_mod.check_all(store, only=only, verbose=True)
        if new_jobs:
            store.upsert(new_jobs)
            rescore_all(store)
        print(f"\n{watch_mod.summarize(results)}")

        # One clear explanation beats thirty identical status lines.
        if any(r["status"] == "needs_browser" for r in results):
            n = sum(1 for r in results if r["status"] == "needs_browser")
            print(f"\n{n} portal(s) could not be checked because they need a "
                  f"rendered page.\n")
            print(watch_col.playwright_hint())

        blocked = [r["name"] for r in results if r["status"] == "blocked"]
        if blocked:
            print(f"\nBlocked by bot protection - these stay a manual check: "
                  f"{', '.join(blocked)}")
        return 0

    if args.action == "checked":
        print(f"{watch_mod.mark_checked(store)} event(s) marked checked")
        return 0
    return 1


def cmd_llm(args) -> int:
    """Inspect the local model setup without running a poll."""
    models = llm_mod.available_models()
    if not models:
        print(f"LM Studio is not reachable at {llm_mod.DEFAULT_URL}.")
        print("Start it and load a model; JobFinder stays fully usable without it.")
        return 1
    picked = args.llm_model or llm_mod.pick_model()
    print(f"LM Studio at {llm_mod.DEFAULT_URL}")
    for m in models:
        mark = " <- selected" if m == picked else ""
        pref = "  (preferred)" if m in llm_mod.PREFERRED else ""
        print(f"  {m}{pref}{mark}")
    store = Store(args.db)
    have = llm_mod.verdicts_for(store, picked)
    print()
    print(f"cached verdicts for {picked}: {len(have)}")
    return 0


def cmd_mailscan(args) -> int:
    """Archive Yahoo Mail application-status emails and link them to jobs.db.

    Read-only against the mailbox; nothing here ever deletes or moves mail.
    """
    from . import mail as mail_mod
    store = Store(args.db)

    if args.alerts_backfill is not None:
        a = mail_mod.backfill_alerts(store, days=args.alerts_backfill or None,
                                     mailbox=args.mailbox,
                                     status=lambda msg: print(msg, flush=True))
        store.set_meta(mail_mod.ALERT_BACKFILL_META, int(time.time()))
        print(f"LinkedIn alerts: {a['cards']} job card(s) in {a['emails']} "
              f"email(s) - {a['new']} new posting(s), {a['refreshed']} already "
              f"known, {a['skipped_aggregators']} repost aggregator card(s) skipped.")
        return 0

    if args.reapply_rules:
        res = mail_mod.reapply_rules(store, status=lambda msg: print(msg, flush=True))
        print(f"Reapplied rules to {res['considered']} archived email(s): "
              f"{res['changed']} corrected."
              + (f" Removed {res['pruned_placeholders']} placeholder row(s) no email "
                 f"points to any more." if res.get("pruned_placeholders") else "")
              + (f" Put back {res['unmarked']} posting(s) an email had marked applied before it moved."
                 if res.get("unmarked") else ""), flush=True)
        from . import applications
        linked = applications.relink_from_mail(store)
        marked = applications.sync_from_mail(store)
        if linked["linked"] or marked:
            print(f"Application emails: {linked['linked']} linked to their postings, {marked} posting(s) marked applied.")
        errors: list = []
        _after_mail(store, errors, res["changed"])
        for line in errors:
            print(line)
        return 0

    if args.urgent:
        try:
            res = mail_mod.scan_urgent(store, status=lambda msg: print(msg, flush=True))
        except RuntimeError as exc:
            print(exc, flush=True)
            return 1
        print(f"Scanned for mail that cannot wait: {res['seen']} new message(s), {res['filed']} filed.")
        if res["filed"]:
            errors = []
            _mail_notices(store, errors)
            for line in errors:
                print(line)
        return 0

    model = None
    if args.llm:
        model = args.llm_model or llm_mod.pick_model()
        if not model:
            print("--llm was passed but no LM Studio model is loaded; "
                  "classifying with rules only.", flush=True)
        else:
            print(f"AI is ON for this scan: {model} classifies whatever the "
                  f"rules cannot place (rules run first either way), AND "
                  f"reclassifies up to {args.reclassify_limit or 'unlimited'} "
                  f"already-archived unknown-kind email(s) the AI has never "
                  f"seen before.", flush=True)
    else:
        print("AI is OFF for this scan (the AI toggle was not checked) - "
              "classifying by rules only.", flush=True)

    llm_workers = args.llm_workers if args.llm_workers is not None \
        else mail_mod.DEFAULT_LLM_WORKERS
    args.reclassify_limit = args.reclassify_limit if args.reclassify_limit is not None \
        else mail_mod.DEFAULT_RECLASSIFY_LIMIT

    try:
        res = mail_mod.scan_with_spam(store, mailbox=args.mailbox,
                            mode="all" if args.all else "incremental",
                            model=model, llm_workers=llm_workers,
                            context_length=args.llm_context,
                            reclassify_limit=args.reclassify_limit,
                            status=lambda msg: print(msg, flush=True))
    except RuntimeError as exc:
        print(exc, flush=True)
        return 1

    scope = "the whole mailbox" if args.all else (
        f"the last {mail_mod.BACKFILL_DAYS} days (first run)" if res["first_run"]
        else "since the last scan")
    print(f"Scanned {scope}: {res['fetched']} message(s) seen, "
          f"{res['archived']} newly archived"
          + (f", {res['refreshed']} already-archived re-checked"
             if res.get("refreshed") else "") + ".")
    if res["archived"]:
        for kind, n in res["kind_counts"].items():
            if n:
                print(f"  {kind}: {n}   (rules only - see the AI line below)")
    if res.get("stopped_early"):
        print("STOPPED EARLY: a batch could not be fetched after retries. "
              "Everything before it is saved and checkpointed; run the scan "
              "again to continue from there.")
    spam = res.get("spam")
    if spam:
        found = {k: v for k, v in spam["kind_counts"].items() if v and k != mail_mod.KIND_UNKNOWN}
        print(f"Spam folder: {spam['fetched']} message(s) seen, {spam['archived']} newly archived"
              + (f" ({', '.join(f'{k} {v}' for k, v in found.items())})" if found else "") + ".")
    elif res.get("spam_error"):
        print(f"Spam folder not read: {res['spam_error']}")
    print(f"Matched to a job in the database: {res['matched_total']} total.")
    from . import applications
    linked = applications.relink_from_mail(store)
    if linked["linked"] or linked["titled"]:
        print(f"Application emails: {linked['linked']} linked to their postings, {linked['titled']} job title(s) read.")
    marked = applications.sync_from_mail(store)
    if marked:
        print(f"Marked {marked} tracked posting(s) applied from their employers' emails.")
        from .filler import run as _run
        _run.tidy_if_open(store)
    after_errors: list = []
    _after_mail(store, after_errors, res["archived"] + (res.get("spam") or {}).get("archived", 0))
    for line in after_errors:
        print(line)
    a = res.get("alerts") or {}
    if a.get("cards"):
        print(f"LinkedIn alerts: {a['cards']} job card(s) - {a['new']} new "
              f"posting(s) added to the job list.")

    # This is the line that fixes "it said mailscan finished" being read as
    # "the AI is done with everything" - a scan finishing and the AI having
    # actually seen the whole backlog are two different claims, and only
    # this line makes the second one.
    rc = res.get("reclassified") or {}
    if model:
        if rc.get("considered"):
            print(f"AI backlog: reclassified {rc['reclassified']}/{rc['considered']} "
                  f"previously-unknown email(s) ({rc['promoted']} promoted to a "
                  f"real kind). "
                  + ("More remain - run mailscan again to continue."
                     if rc["considered"] >= (args.reclassify_limit or float("inf"))
                     else "No backlog remains."))
        else:
            print("AI backlog: nothing to reclassify - every archived email "
                  "has already been seen by the AI at least once.")
    return 0


def cmd_maildraft(args) -> int:
    """Create exactly one Yahoo draft. This command has no send path."""
    from . import mail as mail_mod

    try:
        body = Path(args.body_file).read_text(encoding="utf-8") \
            if args.body_file else args.body
        result = mail_mod.create_draft(args.to, args.subject, body,
                                       from_name=args.from_name,
                                       draft_key=args.draft_key)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Draft not created: {exc}", flush=True)
        return 1

    action = "Created" if result["created"] else "Already present"
    print(f"{action} and verified Yahoo draft in {result['mailbox']}: "
          f"{args.to} | {args.subject}", flush=True)
    return 0


def cmd_outreachscan(args) -> int:
    """Read draft, sent and reply status for one tracked outreach campaign."""
    from . import outreach

    try:
        result = outreach.scan_campaign(args.campaign, days=args.days)
        output = outreach.write_scan_log(result, args.out)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Outreach scan failed: {exc}", flush=True)
        return 1
    counts = {}
    for record in result["records"]:
        counts[record["state"]] = counts.get(record["state"], 0) + 1
    print(f"Scanned {len(result['records'])} outreach record(s): "
          + ", ".join(f"{state}={count}" for state, count in sorted(counts.items()))
          + f". Wrote {output}", flush=True)
    return 0


def cmd_questions(args) -> int:
    """Read application forms (harvest) or show what the answer bank covers."""
    from . import answers, questions
    store = Store(args.db)
    if args.action == "harvest":
        platforms = tuple(args.platforms.split(",")) if args.platforms else questions.PLATFORMS
        questions.harvest(store, per_company=args.per_company, limit=args.limit,
                          platforms=platforms)
        return 0
    cov = answers.coverage(store)
    print(f"{cov['forms']} forms, {cov['questions']} questions ({cov['distinct']} distinct). "
          f"Answered automatically: {cov['automatic_pct']}%")
    print("By action: " + ", ".join(f"{k}={v}" for k, v in sorted(cov["actions"].items())))
    if cov["unlock"]:
        print("\nSettings in answers.local.yaml that would answer the most questions:")
        for u in cov["unlock"][:15]:
            print(f"  {u['questions']:5d}  {u['key']}")
    print("\nMost common questions:")
    for v in cov["top"][:args.top]:
        shown = v["value"] if v["value"] is not None else f"({v['action']})"
        print(f"  {v['companies']:4d}  {v['category_label'][:24]:24s} {str(shown)[:36]:36s} {v['label'][:70]}")
    return 0


def cmd_accounts(args) -> int:
    """Which job sites already hold a candidate account (never passwords)."""
    from datetime import datetime

    from . import accounts
    store = Store(args.db)
    if args.action == "connect":
        from .filler import owner_session
        names = [args.site] if args.site else list(owner_session.SITES)
        if args.check or not args.site:
            wait = owner_session.waiting(store)
            for name in names:
                rec = owner_session.record(store, name)
                state = "connected" if rec.get("status") == "confirmed" else "not connected"
                print(f"{owner_session.SITES[name]['name']:<10} {state}"
                      + (f" ({rec.get('notes')})" if rec.get("notes") else "")
                      + (f"; {wait[name]} open postings wait" if name in wait else ""))
            if not args.site:
                print("Connect one with: python -m jobfinder accounts connect apple|google|microsoft")
            return 0
        return 0 if owner_session.connect(store, args.site) else 1
    if args.action == "seed":
        c = accounts.seed(store)
        print(f"Account record: {c['new']} new, {c['raised']} raised, {c['kept']} unchanged evidence")
        args.action = "list"
    if args.action == "set":
        if not args.key or not args.status:
            print("accounts set needs --key workday:<tenant> and --status")
            return 1
        rec = accounts.set_status(store, args.key, args.status, args.login_hint, args.credential_ref, args.notes)
        print(f"{rec['key']}: {rec['status']} (set by you)")
        return 0
    if args.action == "password":
        import getpass

        import keyring

        from .answers import get, load_profile
        from .filler.signin import credential_ref, shared_ref
        if args.shared:
            # One password for every account on this kind of site (Workday).
            platform = args.shared.lower()
            login = args.login_hint or get(load_profile(), f"accounts.{platform}_login") \
                or get(load_profile(), "identity.email")
            if not login:
                print("Set identity.email first (or pass --login-hint).")
                return 1
            ref = shared_ref(platform)
            if args.check:
                print(f"{ref} ({login}): " + ("saved" if keyring.get_password(ref, login) else "not saved yet"))
                return 0
            pw = getpass.getpass(f"The one password for all your {platform} accounts ({login}); typed here, "
                                 f"saved to Windows Credential Manager as {ref}: ")
            if not pw or getpass.getpass("Once more, to check: ") != pw:
                print("Nothing saved (empty, or the two did not match).")
                return 1
            keyring.set_password(ref, login, pw)
            print(f"Saved as Credential Manager entry {ref}. The filler signs in to and registers {platform} "
                  f"accounts with it; JobFinder never stores or shows it.")
            return 0
        site = accounts.site_of(args.url) if args.url else None
        key = args.key or (site["key"] if site else None)
        if not key or ":" not in key:
            print("accounts password needs --key workday:<tenant> (see accounts list) or --url <posting>")
            return 1
        platform, _, tenant = key.partition(":")
        login = args.login_hint or get(load_profile(), "identity.email")
        if not login:
            print("Set identity.email first (or pass --login-hint).")
            return 1
        pw = getpass.getpass(f"Password for {key} ({login}); typed here, saved to Windows Credential Manager: ")
        if not pw:
            print("Nothing saved.")
            return 1
        ref = credential_ref(platform, tenant)
        keyring.set_password(ref, login, pw)
        accounts.set_status(store, key, "confirmed", login, ref)
        print(f"{key}: saved as Credential Manager entry {ref}; the filler signs in with it from now on.")
        return 0
    if args.action == "mail":
        c = accounts.scan_mailbox(store, days=args.days)
        if c.get("error"):
            print(c["error"])
            return 1
        print(f"Mailbox (headers only, read-only): {c['messages']} account mails; record {c['new']} new, "
              f"{c['raised']} raised, {c['kept']} unchanged")
        args.action = "list"
    if args.action == "log":
        rows = accounts.events(store, key=args.key, company=args.company, limit=args.limit or 50)
        if not rows:
            print("No account events yet.")
        for e in reversed(rows):
            print(f"{datetime.fromtimestamp(e['at']).strftime('%Y-%m-%d %H:%M')}  {e['key'][:28]:28} "
                  f"{(e['company'] or '')[:22]:22} {e['event']:15} {e['detail'] or ''}")
        return 0
    if args.action == "lookup":
        rec = accounts.find(store, args.url or "", args.company or "") if (args.url or args.company) else None
        if not rec:
            print("No record for that employer (or the site keeps no accounts): the filler would register.")
            return 0
        verdict = "sign in" if rec.get("status") in ("confirmed", "likely") else "register"
        print(f"{rec['key']}: {rec['status']}" + ("" if rec.get("known") else " (no record yet)")
              + (f", recorded as {rec['similar_to']}" if rec.get("similar_to") else "") + f" -> the filler would {verdict}")
        for e in (rec.get("evidence") or [])[:5]:
            when = datetime.fromtimestamp(e["at"]).strftime("%Y-%m-%d") if e.get("at") else "-"
            print(f"   {when}  {e.get('kind')}: {e.get('what', '')[:80]}")
        for e in accounts.events(store, key=rec["key"], limit=5):
            print(f"   {datetime.fromtimestamp(e['at']).strftime('%Y-%m-%d')}  filler: {e['event']} {e['detail'] or ''}")
        return 0
    rows = accounts.list_accounts(store, args.platform)
    if not rows:
        print("No accounts recorded. Run: python -m jobfinder accounts seed")
        return 0
    print(f"{'site':34s} {'status':12s} {'by':8s} {'last evidence':13s} company")
    for r in rows:
        last = datetime.fromtimestamp(r["last_seen"]).strftime("%Y-%m-%d") if r.get("last_seen") else "-"
        by = "you" if r["status_source"] == "owner" else "evidence"
        print(f"{r['key'][:34]:34s} {r['status']:12s} {by:8s} {last:13s} {(r.get('company') or '')[:40]}")
    by_status: dict[str, int] = {}
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    print("\n" + ", ".join(f"{k}={v}" for k, v in sorted(by_status.items())))
    return 0


def cmd_guard(args) -> int:
    """Scan stored postings, form questions and mail for text aimed at AI."""
    import json as _json
    from collections import Counter

    from . import questions, untrusted
    store = Store(args.db)
    print("Form questions (label, help text, options):")
    print("  " + ", ".join(f"{k}={v}" for k, v in sorted(questions.rescan(store).items())))
    for v in ("injection", "attention_check", "policy"):
        rows = store.db.execute(
            "SELECT company, label, flags FROM app_questions WHERE flags LIKE ? LIMIT ?",
            (f'%"verdict": "{v}"%', args.examples)).fetchall()
        for r in rows:
            f = _json.loads(r["flags"])
            ex = (f.get("findings") or [{}])[0].get("excerpt", "")
            print(f"    [{v}] {r['company'][:24]}: {r['label'][:60]}  <- {ex[:90]}")
    counts: Counter = Counter()
    examples: dict[str, list] = {}
    live_cut = int(time.time()) - 30 * 86400
    for r in store.db.execute("SELECT company, title, description FROM jobs WHERE description IS NOT NULL "
                              "AND description != '' AND last_seen > ?", (live_cut,)):
        res = untrusted.sanitize(r["description"], "page")
        counts[res.verdict] += 1
        if res.verdict != "clean" and len(examples.setdefault(res.verdict, [])) < args.examples:
            ex = next((f.excerpt for f in res.findings if f.verdict == res.verdict), "")
            examples[res.verdict].append(f"{r['company'][:24]}: {r['title'][:40]}  <- {ex[:100]}")
    print("\nJob descriptions seen in the last 30 days:")
    print("  " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    for v, exs in examples.items():
        for e in exs:
            print(f"    [{v}] {e}")
    mcounts: Counter = Counter()
    for r in store.db.execute("SELECT subject, body, snippet FROM email_events"):
        res = untrusted.sanitize(((r["subject"] or "") + "\n" + (r["body"] or r["snippet"] or ""))[:6000], "email")
        mcounts[res.verdict] += 1
    print("\nArchived emails:")
    print("  " + ", ".join(f"{k}={v}" for k, v in sorted(mcounts.items())))
    return 0


def cmd_pay(args) -> int:
    """Pay ranges for salary answers: build the bank from stored postings,
    show it, or show what one posting would get."""
    from . import pay
    store = Store(args.db)
    if args.action == "bank":
        bank = pay.build_bank(store, days=args.days)
        print(f"read {bank['postings_read']} open U.S. postings from the last {args.days} days; "
              f"{bank['postings_used']} entry-level technical ones state a range; "
              f"{len(bank['bands'])} bands -> {pay.BANK_PATH}")
    if args.action in ("bank", "show"):
        bands = pay.load_bank()["bands"]
        for key, b in sorted(bands.items(), key=lambda kv: -kv[1]["n"]):
            kind, fam, st = key.split("|")
            if (args.state and st != args.state.upper()) or (not args.state and st != "US" and b["n"] < 30):
                continue
            unit = "/hr" if b["unit"] == "hour" else ""
            print(f"  {kind:9} {fam:4} {st:3} n={b['n']:5}  median ${b['p50']:,}{unit}  "
                  f"trimmed mean ${b.get('mean', b['p50']):,}{unit}  spread across employers "
                  f"${b.get('sd', 0):,}{unit}  typical range width {b.get('width', 0.32):.0%}  "
                  f"skew {b.get('skew', 0):+.2f}")
        return 0
    row = store.db.execute("SELECT * FROM jobs WHERE id = ?", (args.job,)).fetchone()
    if not row:
        print(f"no job {args.job}")
        return 1
    job = dict(row)
    q = {"label": "What are your salary expectations?", "kind": "text", "required": True}
    print(f"{job['company']}: {job['title']} ({job['location']})")
    print("  posted range:", pay.posted_range(job.get("description") or ""))
    print("  answer:", pay.salary_answer(q, job))
    return 0


def cmd_apply(args) -> int:
    """Fill and submit applications in the bot's Chrome. Every run that does
    work (a batch, a test batch, resume, one posting) is saved to logs/."""
    from .filler import runlog
    if args.target in ("chrome", "answers", "platforms", "status", "log"):
        return _apply(args)
    from . import answers, resumes
    missing = answers.missing_facts()
    if missing or not resumes.general_pdf().is_file():
        print("The bot will not fill forms yet. Run `python -m jobfinder init`, then:")
        if missing:
            print("  set in answers.local.yaml (or the Answers tab): " + ", ".join(missing))
        if not resumes.general_pdf().is_file():
            print(f"  save your resume as {resumes.general_pdf().relative_to(resumes.ROOT).as_posix()}")
        return 2
    kind = ("batch-test" if args.dry_run else "batch-walk" if getattr(args, "walk", False) else "batch") \
        if args.target == "batch" else         "resume" if args.target == "resume" else ("one-test" if args.dry_run else "one")
    command = " ".join(["apply", args.target] + [
        f"--{k.replace('_', '-')}={v}" for k, v in (("limit", args.limit), ("platforms", args.platforms),
                                                   ("min_score", args.min_score), ("per_company", args.per_company),
                                                   ("prefer_days", getattr(args, "prefer_days", None)),
                                                   ("until_submitted", getattr(args, "until_submitted", None)),
                                                   ("max_attempts", getattr(args, "max_attempts", None)),
                                                   ("wait", args.wait)) if v is not None]
        + [f for f, on in (("--dry-run", args.dry_run), ("--retry", args.retry), ("--review", args.review),
                           ("--walk", getattr(args, "walk", False)),
                           ("--no-scan", getattr(args, "no_scan", False)),
                           ("--no-accounts", getattr(args, "no_accounts", False))) if on])
    with runlog.record(kind, command) as path:
        if path:
            print(f"logging this run to {path}")
        return _apply(args)


def _apply(args) -> int:
    from .filler import browser, run
    if getattr(args, "no_accounts", False):
        from .filler import signin
        signin.ALLOW_ACCOUNTS = False
    if args.target == "chrome":
        browser.launch(url=args.url or "about:blank")
        print(f"Bot Chrome is open (profile {browser.PROFILE}, port {browser.PORT}).\n"
              "Sign in there once to Google, LinkedIn, MyGreenhouse and any Workday sites; sessions are kept.")
        return 0
    store = Store(args.db)
    if args.target == "batch":
        platforms = tuple(p.strip() for p in args.platforms.split(",")) if args.platforms else run.AUTOMATED
        if not args.no_scan:
            print(f"scan check: {run.ensure_recent_scan(store)}")     # postings no older than the last day's scan
        until = getattr(args, "until_submitted", None)
        res = run.run_batch(store, limit=(min(until, 100) if until else args.limit), platforms=platforms,
                            min_score=args.min_score,
                            retry=args.retry, wait_minutes=args.wait, dry_run=args.dry_run,
                            per_company=args.per_company, walk=getattr(args, "walk", False),
                            workers=run.WORKERS if args.workers is None else args.workers,
                            prefer_days=getattr(args, "prefer_days", None), until_submitted=until,
                            max_attempts=getattr(args, "max_attempts", None))
        tally = res["tally"] if args.dry_run else res
        if args.dry_run:
            import json
            out = Path(__file__).resolve().parent.parent / "reports" / f"test_batch_{time.strftime('%Y-%m-%d_%H%M')}.json"
            out.parent.mkdir(exist_ok=True)
            out.write_text(json.dumps(res["report"], indent=1), encoding="utf-8")
            print(f"test batch (nothing typed or submitted); details in {out}")
        print("batch:", ", ".join(f"{k} {v}" for k, v in sorted(tally.items())) or "nothing to do")
        return 0
    if args.target == "resume":
        print(f"finished {run.resume_open_tabs(store, wait_minutes=args.wait or 30)} waiting application(s)")
        return 0
    if args.target == "answers":
        run.answer_pending(store)
        return 0
    if args.target == "platforms":
        print(f"{'system':16} {'open postings':>13} {'share':>6}  bot")
        for r in run.coverage(store):
            print(f"{r['platform']:16} {r['postings']:>13} {r['share']:>5}%  "
                  + ("applies here" if r["automated"] else r["why"]))
        return 0
    if args.target == "log":
        from .filler import runlog
        return runlog.show(args.lines)
    if args.target == "status":
        from .filler import queue
        rows = queue.entries(store)
        for state in ("captcha", "human_check", "trap", "needs_answers", "no_bots", "signin", "gone", "failed",
                      "unconfirmed", "submitted"):
            group = [r for r in rows if r["state"] == state]
            if group:
                print(f"\n{state} ({len(group)})")
                for r in group[:40]:
                    print(f"  {(r['company'] or '')[:24]:24} {(r['title'] or '')[:44]:44} {r['url'][:70]}")
                    if r["reason"] and state != "submitted":
                        print(f"      {r['reason'][:110]}")
        times = run.timing(store)
        if times.get("submitted"):
            x = times["submitted"]
            print(f"\ntime per submitted application: average {x['average']:.0f}s, median {x['median']:.0f}s "
                  f"({x['n']} recorded)")
        sites = [s for s in queue.flags(store) if s["captcha"] or s["human_check"]]
        if sites:
            print("\nsites that showed a CAPTCHA or human check:")
            for s in sites[:20]:
                print(f"  {s['host']:40} CAPTCHA {s['captcha']}  human check {s['human_check']}")
        return 0
    if args.target.startswith("http"):
        row = store.db.execute("SELECT * FROM jobs WHERE url = ?", (args.target,)).fetchone()
        job = dict(row) if row else {"url": args.target, "company": args.company or ""}
    else:
        row = store.db.execute("SELECT * FROM jobs WHERE id = ?", (args.target,)).fetchone()
        if not row:
            print(f"no job {args.target}")
            return 1
        job = dict(row)
    res = run.apply(store, job, review=args.review, dry_run=args.dry_run)
    if args.dry_run:
        for p in res["plan"]:
            r = p["res"]
            print(f"  {r['action']:7} {p['q']['label'][:70]:72} {str(r.get('value'))[:50]}"
                  + (f"   ({r.get('why')[:60]})" if r["action"] in ("ask", "draft") and r.get("why") else ""))
    print(f"{res['outcome']}: {res['url']}")
    return 0 if res["outcome"] in ("submitted", "reviewed", "dry_run", "owner_submitted") else 2


def cmd_essays(args) -> int:
    """essays check | essays show "question" [--job ID]"""
    from . import essays
    if args.action == "check":
        problems = essays.check()
        for p in problems:
            print(" -", p)
        print(f"{len(essays.bank())} essays, {len(essays.guides())} guides: "
              + ("no problems" if not problems else f"{len(problems)} problem(s)"))
        return 1 if problems else 0
    job = None
    if args.job:
        row = Store(args.db).db.execute("SELECT * FROM jobs WHERE id = ?", (args.job,)).fetchone()
        job = dict(row) if row else None
    p = essays.plan(args.question or "", job, use_model=True)
    if not p:
        print("Not an essay question the bank knows: the model writes it from the resume, or it is answered elsewhere.")
        return 0
    print(f"type: {p.kind}{'  (needs something about the employer)' if p.employer else ''}"
          f"{'  (only you can answer this)' if p.owner else ''}")
    for e in p.essays:
        print(f"\n[{e['id']}]\n{e['text'].strip()}")
    return 0


def cmd_resumes(args) -> int:
    """The resume pages: their revisions, how each did, the backup and the folder cleanup."""
    from . import resume_history, resumes
    if args.action == "backfill":
        new = resume_history.backfill()
        print(f"{len(new)} revision(s) added to {resume_history.index_path()}")
        for r in new:
            print(f"  {r['version']:36} {r['revision']}  {r['first_seen']}  {r['source']}")
        return 0
    if args.action == "status":
        rows = resume_history.read_index()
        for name in resume_history.sent_pages():
            path = resumes.path_of(name)
            if not path.is_file():
                print(f"  {Path(name).stem:36} (no PDF)")
                continue
            sha = resume_history.sha_of(path)
            kept = next((r for r in rows if r["version"] == path.stem and r["sha256"] == sha), None)
            n = sum(r["version"] == path.stem for r in rows)
            print(f"  {path.stem:36} {sha[:12]}  {'archived' if kept else 'not archived yet'}  "
                  f"{n} revision(s) kept  {path.relative_to(resumes.ROOT).as_posix()}")
        print(f"{len(rows)} revision(s) in {resume_history.index_path()}")
        return 0
    store = Store(args.db)
    if args.action == "metrics":
        print(resume_history.markdown(resume_history.metrics(store)))
        return 0
    res = resume_history.snapshot(store, mirror=args.mirror)
    for k, v in res.items():
        print(f"  {k}: {v}")
    return 0


def cmd_cover(args) -> int:
    """Make the cover letter for a posting, or check the presets."""
    from . import coverletter
    store = Store(args.db)
    if args.target == "check":
        problems = coverletter.check_presets()
        for line in problems:
            print("  " + line)
        print("presets: " + (f"{len(problems)} problem(s)" if problems else "every plan makes a sendable letter"))
        return 1 if problems else 0
    fmt = "docx" if args.docx else "pdf"
    if args.target == "sample":
        from .filler import run
        made = 0
        for job in run.select_jobs(store, args.limit, per_company=1):
            out = coverletter.make(job, store=store, fmt=fmt, use_model=not args.no_model, log=print)
            if not out:
                print(f"  no letter   {(job['company'] or '')[:22]:22} {(job['title'] or '')[:50]}")
                continue
            made += 1
            m = out["meta"]
            print(f"  {out['words']:3} words  {m['kind']:8} {(job['company'] or '')[:22]:22} {(job['title'] or '')[:44]:44} "
                  f"{'+'.join(m['paragraphs'])}")
            if m.get("asks"):
                print(f"             asks for: {', '.join(m['asks'])}")
            if m.get("focus"):
                print(f"             works on: {m['focus']}")
            elif m.get("focus_raw"):
                print(f"             phrase refused ({m.get('focus_refused')}): {str(m['focus_raw'])[:80]}")
        print(f"{made} letter(s) in {coverletter.OUT}")
        return 0
    if args.target.startswith("http"):
        row = store.db.execute("SELECT * FROM jobs WHERE url = ?", (args.target,)).fetchone()
    else:
        row = store.db.execute("SELECT * FROM jobs WHERE id = ? OR id LIKE ?", (args.target, args.target + "%")).fetchone()
    if not row:
        print(f"no job {args.target}")
        return 1
    out = coverletter.make(dict(row), store=store, fmt=fmt, use_model=not args.no_model, log=print)
    if not out:
        print("no letter made for this posting")
        return 2
    m = out["meta"]
    print(out["text"])
    print()
    print(f"{out['words']} words | {m['kind']} | paragraphs: {', '.join(m['paragraphs'])}")
    if m.get("focus_raw") and not m.get("focus"):
        print(f"the model's phrase was refused ({m.get('focus_refused')}): {m['focus_raw']}")
    print(f"saved: {out['file'] or '(text only)'}")
    return 0


def cmd_answers(args) -> int:
    """Show or change answers.local.yaml (the answer bank's settings)."""
    from . import answers
    if args.action == "set":
        if not args.key or args.value is None:
            print("set needs KEY and VALUE, e.g. answers set identity.zip 23510")
            return 1
        res = answers.save_profile({args.key: args.value})
        print(res.get("error") or f"saved {args.key}")
        return 1 if res.get("error") else 0
    for f in answers.profile_view()["fields"]:
        if f["key"].startswith("eeo.") and not args.all:
            continue                                   # self-ID answers only with --all
        print(f"  {f['key']:44} {f['value'] if f['value'] not in (None, '') else '(not set: asks)'}")
    return 0


def cmd_snapshot(args) -> int:
    """Posting snapshots for offline replay."""
    import json as _json
    import time as _time
    from . import snapstore
    db = args.db
    if args.action == "list":
        since = _time.time() - args.days * 86400 if args.days else None
        rows = snapstore.find(db, company=args.company, outcome=args.outcome, platform=args.platform, since=since,
                              kind=args.kind, job_id=args.job, limit=args.limit)
        for r in rows:
            when = _time.strftime("%Y-%m-%d %H:%M", _time.localtime(r["at"] or 0))
            score = "" if r["replay_score"] is None else f" replay {r['replay_score']:.2f} ({r['replay_outcome']})"
            print(f"{r['id']}  {when}  {r['kind']:5} {r['mode'] or '':6} {r['outcome'] or '':14} "
                  f"{(r['company'] or '')[:24]:24} {(r['title'] or '')[:40]:40} pages {r['pages'] or 0:>2} "
                  f"responses {r['requests'] or 0:>4}{' submit' if r['has_submit'] else ''}{score}")
        print(f"{len(rows)} snapshot(s)")
        return 0
    if args.action == "stats":
        st = snapstore.stats(db)
        mb = lambda n: f"{n / 1e6:.1f} MB"  # noqa: E731
        print(f"{st['snapshots']} snapshots, {st['blobs']} stored files")
        print(f"raw size of what they hold {mb(st['raw_bytes_referenced'])}; distinct files {mb(st['blob_raw_bytes'])} "
              f"raw, {mb(st['blob_stored_bytes'])} with xz; manifests {mb(st['manifest_bytes'])}; "
              f"on disk {mb(st['on_disk_bytes'])} (no cap)")
        for kind, outcome, n in st["by_kind_outcome"]:
            print(f"  {kind:5} {outcome or '-':16} {n}")
        return 0
    if args.action == "errors":            # failures across version-2 recordings, grouped by shape
        from . import snaperrors
        for line in snaperrors.across_lines(snaperrors.across(db, since=snaperrors.since_arg(args.since), limit=args.limit)):
            print(line)
        return 0
    if args.action == "migrate":
        n = snapstore.migrate_legacy(db, older_than_days=args.older_days)
        print(f"{n} page snapshot(s) moved from logs/snapshots into the store")
        return 0
    if args.action == "prune":
        if not args.max_gb:
            print("there is no cap; give --max-gb to prune to a size")
            return 1
        gone = snapstore.prune(db, int(args.max_gb * 1e9))
        print(f"{len(gone)} snapshot(s) removed")
        return 0
    if not args.id:
        print("give a snapshot id (snapshot list)")
        return 1
    if args.action == "show":
        m = snapstore.read_manifest(args.id)
        j = m.get("job") or {}
        print(f"{m['id']}: {j.get('company')}: {j.get('title')} ({j.get('platform')}), {m.get('mode')}, "
              f"{m.get('outcome')} {m.get('reason') or ''}")
        print(f"  {len(m.get('requests') or [])} responses, {(m.get('stats') or {}).get('missing_bodies', 0)} without a "
              f"body; Submit recorded: {'yes' if m.get('submit_seq') is not None else 'no'}; signed in: "
              f"{'yes' if m.get('signed_in') else 'no'}")
        for pg in m.get("pages") or []:
            print(f"  {pg.get('label')} {pg.get('n')}: {len(pg.get('steps') or [])} fields  {(pg.get('url') or '')[:100]}")
        for note in m.get("notes") or []:
            print(f"  note: {note}")
        if args.errors:
            from . import snaperrors
            for line in snaperrors.show_lines(m):
                print(line)
        return 0
    if args.action == "open":
        print(snapstore.open_snapshot(args.id))
        return 0
    if args.action == "delete":
        print(f"{snapstore.delete(db, args.id) / 1e6:.2f} MB freed")
        return 0
    if args.action == "replay":
        from . import replay
        out = replay.run(args.id, db_path=db, submit=args.submit, headed=args.headed,
                         recorded_answers=args.recorded_answers, log=(lambda *a: None) if args.json else print)
        if args.json:
            print(_json.dumps(out, default=str))
            return 0
        print(f"\nreplay of {out['id']} ({out['company']}): score {out['score']:.2f}, pages {out['replay_pages']} of "
              f"{out['live_pages']}, outcome {out['outcome']} (live {out['live_outcome']}, expected {out['expected']}), "
              f"{out['seconds']}s")
        print("  served: " + ", ".join(f"{k} {v}" for k, v in out["served"].items() if v))
        for p in out["pages"]:
            if p["match"] < 1:
                print(f"  page {p['page']}: {p['match']:.2f}  missing {p['missing'][:4]}  new {p['new'][:4]}")
        for a in out["answers_changed"][:20]:
            print(f"  answer changed on page {a['page']}: {a['label'][:80]}: {a['live']!s:.40} -> {a['replay']!s:.40}")
        for m in out["missing"][:10]:
            print(f"  not in the recording: {m}")
        for d in out.get("submit_differences") or []:
            print(f"  at Submit: {d}")
        return 0
    return 1


def cmd_storage(args) -> int:
    from . import answers, bankdb
    store = Store(args.db)
    bankdb.ensure_schema(store)
    if args.action == "status":
        p = answers.load_profile()
        for layer, default in bankdb.LAYERS.items():
            print(f"  {layer:20} {'on ' if bankdb.enabled(p, layer) else 'off'}  (default {'on' if default else 'off'})")
        n = store.db.execute("SELECT COUNT(*) FROM application_answers").fetchone()[0]
        e = store.db.execute("SELECT COUNT(*) FROM question_examples").fetchone()[0]
        r = store.db.execute("SELECT COUNT(*), COALESCE(SUM(uses), 0) FROM answer_rules").fetchone()
        print(f"  ledger rows {n}; meaning index {e} examples; reviewed answers {r[0]} (used {r[1]} times)")
        return 0
    if args.action == "rollback":
        answers.save_profile({f"storage.{k}": "false" for k in bankdb.LAYERS})
        print("every storage v2 layer is off (the ledger still records; it changes no answer). "
              "Code before it: git checkout pre-storage-v2")
        return 0
    if args.action == "enable":
        if args.layer not in bankdb.LAYERS:
            print(f"layers: {', '.join(bankdb.LAYERS)}")
            return 1
        answers.save_profile({f"storage.{args.layer}": "true"})
        print(f"{args.layer} on")
        return 0
    if args.action == "backfill":
        print(f"{bankdb.backfill(store)} answers added to the ledger from fill_runs")
        return 0
    if args.action == "build-index":
        print(f"{bankdb.build_index(store)} questions embedded")
        return 0
    if args.action == "where":
        rows = bankdb.where(store, args.label, args.value, args.topic, args.sent)
        for r in rows:
            print(f"{time.strftime('%Y-%m-%d', time.localtime(r['at'] or 0))} {r['outcome']:13} {str(r['company'])[:24]:24} "
                  f"{str(r['label'])[:70]!r} -> {str(r['value'])[:40]!r} [{r['source']}]")
        print(f"{len(rows)} answers")
        return 0
    return 1


def cmd_remember(args) -> int:
    """Answers you gave on forms, reused when the same question comes back."""
    from . import remembered
    store = Store(args.db)
    if args.action == "add":
        if not (args.label and args.value):
            print("add needs --label and --value")
            return 1
        opts = [o.strip() for o in (args.options or "").split("|") if o.strip()]
        q = {"label": args.label, "options": opts, "kind": "select" if opts else "text"}
        ok = remembered.remember(store, q, args.value, company=args.company,
                                 per_company=True if args.company else None)
        print("saved" if ok else "not saved (a trap or bot-check question is never remembered)")
        return 0 if ok else 1
    if args.action == "forget":
        print("removed" if args.id and remembered.forget(store, args.id) else "no such answer")
        return 0
    if args.action == "confirm":
        print("confirmed: now your own answer" if args.id and remembered.confirm(store, args.id)
              else "no such model answer")
        return 0
    if args.action == "review":
        rows = remembered.review(store)
        for r in rows:
            where = f" [{r['company_norm']}]" if r["company_norm"] else ""
            print(f"  {r['id']:4}  {r['label'][:80]}{where}\n        -> {r['value'][:90]}  (used {r['uses']}x)")
        print(f"{len(rows)} answers the local model picked and kept; confirm one with: remember confirm --id N")
        return 0
    if args.action == "new":
        rows = remembered.new_questions(store, args.limit or 40)
        for r in rows:
            print(f"  {r['postings']:3}x  [{r['how']:10}] {r['label'][:90]}\n        {r['category'] or '?'} -> {str(r['value'])[:70]}"
                  f"   ({r['companies'].replace('|', ', ')[:60]})")
        print(f"{len(rows)} questions the bank did not answer itself; add a rule (answers.py / bank_tail.py) for the common ones")
        return 0
    rows = remembered.list_all(store)
    for r in rows:
        where = f" [{r['company_norm']}]" if r["company_norm"] else ""
        print(f"  {r['id']:4}  {r['label'][:70]}{where}\n        -> {r['value'][:90]}  (used {r['uses']}x)")
    print(f"{len(rows)} remembered answers")
    return 0


def cmd_people(args) -> int:
    from . import people
    store = Store(args.db)
    if args.action == "import":
        if not args.file:
            print("people import needs --file Connections.csv")
            return 1
        res = people.import_connections(store, Path(args.file).read_text(encoding="utf-8-sig"))
        print(f"Read {res['read']} connections, saved {res['saved']}.")
        return 0
    if args.action == "for":
        if not args.company:
            print("people for needs --company")
            return 1
        links = people.search_links(args.company, args.title or "")
        print(f"Searches for {args.company} (open these in your browser):")
        for l in links:
            print(f"  {l['label']:28s} {l['url']}")
        rows = [p for p in people.all_people(store)["people"]
                if (p.get("company") or "").lower() == args.company.lower()]
        print(f"\n{len(rows)} saved people at {args.company}")
        for p in sorted(rows, key=lambda p: -p["warmth"]):
            print(f"  {p['relation_label']:28s} {p['name']} - {p.get('title') or ''}")
        return 0
    if args.action == "add":
        if not args.name:
            print("people add needs --name (and --company, --relation, --knows as they apply)")
            return 1
        res = people.add_person(store, args.name, args.company or "", args.title or "", args.url or "",
                                relation=args.relation or "known", knows=args.knows or "")
        print(res.get("error") or f"Saved {args.name} (id {res['id']}).")
        return 1 if res.get("error") else 0
    if args.action == "reach":
        o = people.overview(store)
        w = o["week"]
        print(f"This week: {w['sent']} sent, {w['replies']} replies, {w['referred']} referrals; {w['people']} people saved.")
        for d in o["follow_ups"]:
            print(f"  follow up   {d['name']} ({d['company'] or 'no employer'}): sent {d['days']}d ago")
        print("Reach out first (open the People tab for searches and notes):")
        for r in o["reach"]:
            who = ", ".join(p["name"] for p in r["people"][:3]) or "nobody saved yet"
            said = f"  [{r['outreach']['label']}]" if r.get("outreach") else ""
            print(f"  {(r['company'] or '')[:24]:24} {(r['title'] or '')[:46]:46} {who}{said}")
        return 0
    d = people.all_people(store)
    print(f"{d['total']} people. " + ", ".join(f"{k}={v}" for k, v in sorted(d["counts"].items())))
    return 0


def cmd_init(args) -> int:
    """Make your own copies of the example files."""
    made = settings.init()
    for name in made:
        print(f"  made {name}")
    print(f"{len(made)} file(s) made. Fill them in; they are git-ignored." if made else "Nothing to do: every personal file exists.")
    return 0


def cmd_serve(args) -> int:
    from pathlib import Path

    from .web import server as _server
    from .web.server import serve, supervise
    _server.SUPERVISED = bool(args.child)
    if args.child or args.no_reload:
        serve(db_path=args.db, port=args.port, root=Path.cwd(), open_browser=not args.no_open)
    else:      # a supervisor that restarts the dashboard after every code update
        supervise(db_path=args.db, port=args.port, root=Path.cwd(), open_browser=not args.no_open)
    return 0


def cmd_stats(args) -> int:
    store = Store(args.db)
    rescore_all(store)
    counts = store.counts()
    print("status:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "empty")
    rows = store.db.execute(
        "SELECT tier, COUNT(*) n, ROUND(AVG(score),3) avg FROM jobs "
        "WHERE status='new' GROUP BY tier ORDER BY n DESC LIMIT 15").fetchall()
    print("\n tier      n   avg score")
    for r in rows:
        print(f"  {r['tier'] or '?':8s} {r['n']:5d}   {r['avg']}")
    top = store.query("status='new'", order="score DESC", limit=10)
    print("\n top scoring open postings:")
    for r in top:
        print(f"  {r['score']:.2f}  {r['variant'] or '?':4s} {r['company'][:22]:24s} {r['title'][:52]}")
    return 0


def cmd_boards(args) -> int:
    """Board discovery (jobfinder/discovery.py): find companies' own boards, read each once, register the fitting ones."""
    import json as _json
    from . import discovery
    store = Store(args.db)
    discovery.ensure(store.db)
    if args.action == "status":
        st = discovery.status(store)
        print("candidates by platform and verdict:")
        for platform, verdicts in sorted(st["by_platform"].items()):
            print(f"  {platform:16s} " + ", ".join(f"{v} {n}" for v, n in sorted(verdicts.items(), key=lambda kv: -kv[1])))
        print("found by: " + ", ".join(f"{k} {n}" for k, n in sorted(st["by_source"].items(), key=lambda kv: -kv[1])))
        for k, v in st["last"].items():
            print(f"  last {k.split('_')[1]} run: {time.strftime('%Y-%m-%d %H:%M', time.localtime(int(v))) if v else 'never'}")
        return 0
    if args.action == "list":
        q = "SELECT * FROM board_candidates WHERE 1=1"
        params: list = []
        if args.verdict:
            q += " AND verdict=?"
            params.append(args.verdict)
        if args.platform:
            q += " AND platform=?"
            params.append(args.platform)
        q += " ORDER BY COALESCE(fits, 0) DESC, first_seen LIMIT ?"
        params.append(args.limit)
        for r in store.db.execute(q, params):
            titles = _json.loads(r["titles"] or "[]")
            print(f"{r['verdict']:10s} {r['platform']:15s} {r['slug'][:34]:34s} {str(r['company'] or '?')[:28]:28s} "
                  f"fits {r['fits'] if r['fits'] is not None else '-':>3}  {', '.join(_json.loads(r['found_by'] or '[]'))[:40]}"
                  + (f"\n{'':12s}e.g. {titles[0][:90]}" if titles else ""))
        return 0
    if args.action == "reject":
        if not (args.platform and args.slug):
            print("reject needs --platform and --slug")
            return 1
        gone = discovery.reject(store, args.platform, args.slug)
        print(f"{args.platform}:{args.slug} rejected" + ("; its line left sources_discovered.yaml" if gone else ""))
        return 0
    if discovery.busy(store):
        print("A bot batch or a scan is running; board discovery writes nothing meanwhile. Try again after it.")
        return 1
    if args.action == "probe":
        print(discovery.probe(store, limit=args.limit, platforms=(args.platform,) if args.platform else None))
        return 0
    if args.action == "recheck":
        res = discovery.recheck(store)
        print(f"read {res['asked']} registered board(s) again: {res['kept']} kept, {res['dropped']} dropped"
              + (": " + ", ".join(str(n) for n in res["names"]) if res["names"] else ""))
        return 0
    if args.action == "register":
        out = discovery.register(store, limit=args.max, dry_run=args.dry_run)
        print(f"{'would register' if args.dry_run else 'registered'} {len(out)} board(s)")
        for e in out:
            print(f"  {e['platform']:15s} {e['slug'][:30]:30s} {e['name'][:30]:30s} {e['tiers']}  {e['note'][:70]}")
        return 0
    finders = discovery.FINDERS if args.source in (None, "all") else tuple(args.source.split(","))
    discovery.run(store, finders, do_probe=not args.no_probe, do_register=not args.no_register)
    return 0


def cmd_sources(args) -> int:
    cfg = config.load()
    by_platform: dict[str, int] = {}
    for c in cfg.get("companies", []):
        by_platform[c.get("platform", "?")] = by_platform.get(c.get("platform", "?"), 0) + 1
    print("registry:", sum(by_platform.values()), "companies")
    for p, n in sorted(by_platform.items(), key=lambda kv: -kv[1]):
        mark = "  (wired)" if p in ALL_PLATFORMS else ""
        print(f"  {n:3d}  {p}{mark}")
    print(f"  {len(cfg.get('unresolved', []))} unresolved (browser tier)")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="jobfinder")
    p.add_argument("--db", default="jobs.db")
    sub = p.add_subparsers(dest="cmd", required=True)

    def poll_args(sp):
        sp.add_argument("--platforms",
                        help="comma list; default greenhouse,ashby,lever,workday")
        sp.add_argument("--tiers", help="comma list, e.g. A,B,X")
        sp.add_argument("--no-trackers", action="store_true",
                        help="skip the GitHub new-grad trackers")
        sp.add_argument("--no-yc", action="store_true",
                        help="skip Y Combinator's Work at a Startup boards")
        sp.add_argument("--no-feeds", action="store_true",
                        help="skip the RSS/JSON feeds and USAJOBS")
        sp.add_argument("--jobspy", action="store_true",
                        help="also sweep LinkedIn/Indeed/Google via JobSpy (slow)")
        sp.add_argument("--no-enrich", action="store_true",
                        help="skip per-requisition JD fetches for Workday")
        sp.add_argument("--no-mail", action="store_true",
                        help="skip the incremental mail scan (application "
                             "emails and LinkedIn job alerts)")
        sp.add_argument("--llm", action="store_true",
                        help="classify titles with a local LM Studio model")
        sp.add_argument("--llm-model",
                        help="model id; default Bonsai 2 (ternary), else the 1-bit Bonsai")
        sp.add_argument("--llm-min-score", type=float, default=0.25,
                        help="only classify postings already scoring this high")
        sp.add_argument("--llm-cap", type=int, default=300,
                        help="max postings to classify per run")
        sp.add_argument("--seed", action="store_true",
                        help="mark everything as pre-existing inventory")
        sp.add_argument("--no-stale", action="store_true",
                        help="skip asking job sites about postings no scan has "
                             "found for a week, and the 45-day close")
        sp.add_argument("-v", "--verbose", action="store_true")
        return sp

    pl = poll_args(sub.add_parser(
        "poll", help="collect from every source, score, tag and write the brief"))
    pl.add_argument("--out", default="daily_brief.md")
    pl.set_defaults(func=cmd_poll)

    b = sub.add_parser("brief", help="render daily_brief.md")
    b.add_argument("--out", default="daily_brief.md")
    b.add_argument("--print", action="store_true")
    b.set_defaults(func=cmd_brief)

    d = poll_args(sub.add_parser("daily", help="alias for poll"))
    d.add_argument("--out", default="daily_brief.md")
    d.add_argument("--print", action="store_true")
    d.set_defaults(func=cmd_daily)

    g = sub.add_parser("gaps", help="what postings ask for that we cannot claim")
    g.add_argument("--out", default="gaps.md")
    g.add_argument("--min-score", type=float, default=0.45)
    g.add_argument("--print", action="store_true")
    g.set_defaults(func=cmd_gaps)

    mk = sub.add_parser("market", help="check market claims against the collected postings")
    mk.add_argument("--out", default="market.md")
    mk.add_argument("--print", action="store_true")
    mk.set_defaults(func=cmd_market)

    tg = sub.add_parser("tag", help="re-tag after editing factbase.yaml")
    tg.set_defaults(func=cmd_tag)

    bn = sub.add_parser("ban", help="the banned companies (sources.yaml banned_companies): list what is still held, "
                                    "or clean it out")
    bn.add_argument("action", nargs="?", choices=["list", "clean"], default="list")
    bn.set_defaults(func=cmd_ban)

    st = sub.add_parser("stale", help="ask job sites about every posting no scan has "
                                      "found for a week, then apply the 45-day close")
    st.add_argument("--dry-run", action="store_true",
                    help="report what would close; change nothing")
    st.add_argument("--priority", action="store_true",
                    help="ask only about the postings Apply today and the bot reach first (availability.py)")
    st.add_argument("--audit", action="store_true",
                    help="re-ask a sample of the postings checks closed and reopen any the site says are up")
    st.set_defaults(func=cmd_stale)

    tr = sub.add_parser("track", help="applications.csv")
    tr.add_argument("--out", default="applications.csv")
    tr.add_argument("--min-score", type=float, default=0.55)
    tr.add_argument("--backlog", action="store_true",
                    help="also include pre-seed postings (a large one-off dump)")
    tr.add_argument("--summary", action="store_true",
                    help="response rate by channel instead of regenerating")
    tr.set_defaults(func=cmd_track)

    pl = sub.add_parser("pipeline", help="submitted applications and their emails: stats, Sankey text, CSV export")
    pl.add_argument("action", nargs="?", default="stats", choices=["stats", "sankey", "export", "fast"])
    pl.add_argument("--how", choices=["bot", "by hand", "from email"], help="only applications made this way")
    pl.add_argument("--days", type=int, help="only applications of the last N days")
    pl.add_argument("--split", action="store_true", help="sankey: split Applied by how I applied")
    pl.add_argument("--by", choices=["how", "family", "tier", "focus", "resume", "revision", "contact"],
                    help="stats: applications and how far they got, grouped this way")
    pl.add_argument("--within", type=float, default=2.0,
                    help="fast: rejections within this many days of applying, with the knockout answers sent (default 2)")
    pl.set_defaults(func=cmd_pipeline)

    w = sub.add_parser("watches", help="browser tier for portals with no API")
    w.add_argument("action", choices=["plan", "check", "checked"])
    w.add_argument("--only", help="comma list of target names")
    w.set_defaults(func=cmd_watches)

    lm = sub.add_parser("llm", help="show LM Studio models and cached verdicts")
    lm.add_argument("--llm-model")
    lm.set_defaults(func=cmd_llm)

    ms = sub.add_parser("mailscan", help="archive Yahoo application-status emails")
    ms.add_argument("--mailbox", default="INBOX")
    ms.add_argument("--all", action="store_true",
                    help="scan the whole mailbox instead of just what is new "
                         "since the last scan (dedup makes this safe to repeat)")
    ms.add_argument("--llm", action="store_true",
                    help="fall back to a local model for emails the rules "
                         "cannot classify")
    ms.add_argument("--llm-model")
    ms.add_argument("--llm-workers", type=int, default=None,
                    help="how many emails the AI fallback classifies at once, "
                         "via concurrent independent requests (default: "
                         "JOBFINDER_MAIL_LLM_WORKERS env var, or 4)")
    ms.add_argument("--llm-context", type=int, default=None,
                    help="best-effort: ask LM Studio to load the model with "
                         "this context length first, so it has headroom to "
                         "share across --llm-workers concurrent slots")
    ms.add_argument("--reclassify-limit", type=int, default=None,
                    help="with --llm: also reclassify up to this many "
                         "already-archived unknown-kind emails the AI has "
                         "never seen (default: JOBFINDER_MAIL_RECLASSIFY_LIMIT "
                         "env var, or 500; 0 = unlimited)")
    ms.add_argument("--alerts-backfill", type=int, nargs="?", const=0,
                    default=None, metavar="DAYS",
                    help="re-read archived LinkedIn job-alert emails from the "
                         "last DAYS days (default: linkedin_alerts.max_age_days "
                         "in sources.yaml) and add their postings")
    ms.add_argument("--reapply-rules", action="store_true",
                    help="re-run the rule classifier against every archived "
                         "email and correct any whose verdict changes under "
                         "the current rules - use after editing mail.py's "
                         "regexes, the same way 'tag' re-applies factbase.yaml")
    ms.add_argument("--urgent", action="store_true",
                    help="only file new interviews, assessments, offers and requests (safe beside a bot run)")
    ms.set_defaults(func=cmd_mailscan)

    md = sub.add_parser("maildraft", help="create and verify one Yahoo draft; never sends")
    md.add_argument("--to", required=True, help="one recipient email address")
    md.add_argument("--subject", required=True)
    body = md.add_mutually_exclusive_group(required=True)
    body.add_argument("--body", help="plain-text draft body")
    body.add_argument("--body-file", help="UTF-8 plain-text draft body file")
    md.add_argument("--from-name", default=settings.get("outreach.from_name", ""))
    md.add_argument("--draft-key", help="optional idempotency key for this one draft")
    md.set_defaults(func=cmd_maildraft)

    oscan = sub.add_parser("outreachscan", help="read tracked Yahoo outreach status; never sends")
    oscan.add_argument("--campaign", required=True, help="YAML outreach campaign manifest")
    oscan.add_argument("--days", type=int, default=90)
    oscan.add_argument("--out", default="outreach/outreach-status.json")
    oscan.set_defaults(func=cmd_outreachscan)

    qs = sub.add_parser("questions", help="read application forms, or report answer-bank coverage")
    qs.add_argument("action", choices=["harvest", "report"])
    qs.add_argument("--per-company", type=int, default=2,
                    help="forms to read per company (a company's form rarely varies)")
    qs.add_argument("--limit", type=int, default=600, help="max forms per harvest")
    qs.add_argument("--platforms", help="comma list; default greenhouse,ashby,lever")
    qs.add_argument("--top", type=int, default=40, help="questions to list in the report")
    qs.set_defaults(func=cmd_questions)

    ac = sub.add_parser("accounts", help="which job sites already hold a candidate account (no passwords)")
    ac.add_argument("action", choices=["list", "seed", "set", "lookup", "password", "log", "mail", "connect"],
                    help="password: save a password (hidden) to Credential Manager; log: what the filler did; "
                         "lookup: sign in or register for a company; mail: rescan the mailbox's account mail; "
                         "connect: sign in yourself once to Apple, Google or Microsoft in the bot's Chrome")
    ac.add_argument("site", nargs="?", choices=["apple", "google", "microsoft"],
                    help="for connect: the site; with --check, says which are connected")
    ac.add_argument("--shared", help="for password: the site whose accounts all use one password, e.g. workday")
    ac.add_argument("--check", action="store_true", help="for password --shared: say whether it is saved")
    ac.add_argument("--company", help="for lookup/log: an employer's name")
    ac.add_argument("--limit", type=int, help="for log: how many lines")
    ac.add_argument("--days", type=int, help="for mail: only mail from the last N days")
    ac.add_argument("--platform", help="workday, successfactors, taleo, icims, oracle")
    ac.add_argument("--key", help="for set: platform:tenant, e.g. workday:capitalone")
    ac.add_argument("--status", help="for set: " + ", ".join(
        ("confirmed", "likely", "invited", "passwordless", "none", "locked", "unknown")))
    ac.add_argument("--login-hint", dest="login_hint", help="for set: which address you signed up with")
    ac.add_argument("--credential-ref", dest="credential_ref",
                    help="for set: name of the Windows Credential Manager entry (never the password)")
    ac.add_argument("--notes", help="for set: free text")
    ac.add_argument("--url", help="for lookup: a posting or apply link")
    ac.set_defaults(func=cmd_accounts)

    gd = sub.add_parser("guard", help="scan stored postings, form questions and mail for text aimed at AI")
    gd.add_argument("action", choices=["scan"])
    gd.add_argument("--examples", type=int, default=6, help="examples to show per verdict")
    gd.set_defaults(func=cmd_guard)

    py = sub.add_parser("pay", help="pay ranges for salary answers (preferences.salary: auto)")
    py.add_argument("action", choices=["bank", "show", "posting"])
    py.add_argument("--days", type=int, default=180, help="for bank: postings first seen in this many days")
    py.add_argument("--state", help="for show: one state, e.g. VA")
    py.add_argument("--job", type=int, help="for posting: a job id")
    py.set_defaults(func=cmd_pay)

    ap = sub.add_parser("apply", help="fill and submit an application in the bot's Chrome")
    ap.add_argument("target", help="chrome | batch | resume | answers | status | log | platforms | a job id | an application URL")
    ap.add_argument("--limit", type=int, default=10, help="for batch: postings to apply to")
    ap.add_argument("--platforms", help="for batch: comma list; default every system the bot can drive (see apply platforms)")
    ap.add_argument("--min-score", dest="min_score", type=float, default=None,
                    help="for batch: lowest score (default sources.yaml role_focus.bot_min_score, 0.40)")
    ap.add_argument("--retry", action="store_true", help="for batch: retry postings that were waiting for you")
    ap.add_argument("--per-company", dest="per_company", type=int, default=2,
                    help="for batch: most postings from one employer in one run (0 = no limit)")
    ap.add_argument("--until-submitted", dest="until_submitted", type=int, default=None,
                    help="for batch: keep choosing postings until this many are submitted, no eligible posting is "
                         "left, or you press Stop (or --max-attempts have been handed out); --limit is then only the "
                         "first helping")
    ap.add_argument("--max-attempts", dest="max_attempts", type=int, default=None,
                    help="for batch with --until-submitted: most postings handed to a worker (default: no limit)")
    ap.add_argument("--prefer-days", dest="prefer_days", type=int, default=None,
                    help="for batch: take postings newer than this many days first (0 = no preference; default "
                         "sources.yaml role_focus.bot_prefer_days, 30)")
    ap.add_argument("--no-scan", dest="no_scan", action="store_true",
                    help="for batch: skip the scan that runs first when the last one is over 24 hours old")
    ap.add_argument("--wait", type=float, default=0,
                    help="for batch/resume: minutes to watch tabs left for you afterwards (default 0: an unattended "
                         "run ends when its postings are done; the first account run sat 30 minutes in this phase)")
    ap.add_argument("--review", action="store_true", help="fill, then stop before Submit")
    ap.add_argument("--dry-run", dest="dry_run", action="store_true",
                    help="read the form and show the planned answers; type nothing")
    ap.add_argument("--company", help="company name when the URL is not in the database")
    ap.add_argument("--workers", type=int, default=None,
                    help="for batch: applications in flight at once (default 4; 1 = one after another)")
    ap.add_argument("--walk", action="store_true",
                    help="go through every page of each posting (signing in as a run does) without ever pressing "
                         "Submit, and leave the queue as it is: finds a site's failures before a real run")
    ap.add_argument("--no-accounts", dest="no_accounts", action="store_true",
                    help="for batch: never sign in, register or enter emailed codes; pages that ask are left for you")
    ap.add_argument("--lines", type=int, default=60, help="for log: how many of the newest log's last lines to show")
    ap.add_argument("--url", help="for chrome: a page to open")
    ap.set_defaults(func=cmd_apply)

    cv = sub.add_parser("cover", help="make the cover letter for a posting from cover_letters/presets.yaml")
    cv.add_argument("target", help="a job id | a posting URL | check (test the presets) | sample (letters for the next postings)")
    cv.add_argument("--docx", action="store_true", help="save .docx only; default also makes a PDF through Word")
    cv.add_argument("--no-model", dest="no_model", action="store_true",
                    help="leave out the one sentence that needs the local model")
    cv.add_argument("--limit", type=int, default=8, help="for sample: how many postings")
    cv.set_defaults(func=cmd_cover)
    rs = sub.add_parser("resumes", help="resume revisions sent, how each version did, and backups")
    rs.add_argument("action", choices=["status", "backfill", "metrics", "snapshot"],
                    help="status: current pages and their revisions | backfill: archive every revision git holds | "
                         "metrics: print how each version and revision did | snapshot: archive the pages and write "
                         "today's metrics under resumes/metrics")
    rs.add_argument("--mirror", help="snapshot: also copy resumes/history and resumes/metrics to this folder")
    rs.set_defaults(func=cmd_resumes)
    es = sub.add_parser("essays", help="the essay bank (essays/bank.yaml): check it, or show what a question would get")
    es.add_argument("action", choices=["check", "show"])
    es.add_argument("question", nargs="?", help="for show: the essay question")
    es.add_argument("--job", help="for show: a job id, to pick the essay closest to that posting")
    es.set_defaults(func=cmd_essays)

    an = sub.add_parser("answers", help="show or change the answer bank's settings (answers.local.yaml)")
    an.add_argument("action", choices=["show", "set"])
    an.add_argument("key", nargs="?", help="for set: e.g. identity.zip")
    an.add_argument("value", nargs="?", help="for set: the value")
    an.add_argument("--all", action="store_true", help="for show: include the self-ID answers")
    an.set_defaults(func=cmd_answers)

    rm = sub.add_parser("remember", help="answers you gave on forms, reused next time")
    rm.add_argument("action", choices=["list", "add", "forget", "review", "confirm", "new"])
    rm.add_argument("--limit", type=int, help="for new: how many questions to show")
    rm.add_argument("--label", help="for add: the question as the form words it")
    rm.add_argument("--value", help="for add: your answer (for a list question, the option's text)")
    rm.add_argument("--options", help="for add: the form's options, separated by |")
    rm.add_argument("--company", help="for add: keep the answer for this company only")
    rm.add_argument("--id", type=int, help="for forget: the answer's id from list")
    rm.set_defaults(func=cmd_remember)
    sg = sub.add_parser("storage", help="answer bank storage v2: status, rollback, enable LAYER, backfill, build-index, "
                                        "where (the ledger)")
    sg.add_argument("action", choices=["status", "rollback", "enable", "backfill", "build-index", "where"])
    sg.add_argument("layer", nargs="?", help="for enable: facts, routing, review_before_reuse, focused_prompts")
    sg.add_argument("--label", help="for where: words of the question")
    sg.add_argument("--value", help="for where: words of the answer")
    sg.add_argument("--topic", help="for where: the bank topic")
    sg.add_argument("--sent", action="store_true", help="for where: submitted applications only")
    sg.set_defaults(func=cmd_storage)

    sn = sub.add_parser("snapshot", help="posting snapshots for offline replay: list, show, open, replay, stats, "
                                         "migrate, delete, prune")
    sn.add_argument("action", choices=["list", "show", "open", "replay", "stats", "migrate", "delete", "prune", "errors"])
    sn.add_argument("id", nargs="?", help="a snapshot id (from list)")
    sn.add_argument("--company", help="list: employers whose name starts with this")
    sn.add_argument("--outcome", help="list: submitted, failed, walked, needs_answers, ...")
    sn.add_argument("--platform", help="list: workday, oracle, greenhouse, ...")
    sn.add_argument("--kind", choices=["full", "page"], help="list: full recordings or last-page copies")
    sn.add_argument("--job", help="list: a posting id")
    sn.add_argument("--days", type=float, help="list: only the last N days")
    sn.add_argument("--limit", type=int, default=50)
    sn.add_argument("--submit", action="store_true", help="replay: press Submit when the recording holds one")
    sn.add_argument("--headed", action="store_true", help="replay: show the browser")
    sn.add_argument("--recorded-answers", action="store_true",
                    help="replay: take the model's answers from the live run (no model, much faster)")
    sn.add_argument("--json", action="store_true", help="replay: print the result as JSON")
    sn.add_argument("--older-days", type=float, default=7.0, help="migrate: files older than this many days")
    sn.add_argument("--max-gb", type=float, help="prune: delete oldest snapshots until the store fits (no cap otherwise)")
    sn.add_argument("--errors", action="store_true", help="show: each field that failed, with plan, held value, the "
                                                          "form's message, list counts and the screenshot")
    sn.add_argument("--since", help="errors: recordings since 'YYYY-MM-DD HH:MM'")
    sn.set_defaults(func=cmd_snapshot)

    pp = sub.add_parser("people", help="people to contact for referrals; never sends anything")
    pp.add_argument("action", choices=["list", "import", "for", "add", "reach"])
    pp.add_argument("--file", help="LinkedIn Connections.csv for import")
    pp.add_argument("--company", help="company for 'for'; the person's employer for 'add'")
    pp.add_argument("--title", help="job title for 'for' (picks the role search); the person's title for 'add'")
    pp.add_argument("--name", help="add: the person's name")
    pp.add_argument("--relation", help="add: professor, maintainer, counselor, event, known, connection, alumni, ...")
    pp.add_argument("--knows", help="add: employers this person knows people at, comma separated")
    pp.add_argument("--url", help="add: a profile link")
    pp.set_defaults(func=cmd_people)

    ini = sub.add_parser("init", help="first run: make your own copies of the example files")
    ini.set_defaults(func=cmd_init)

    sv = sub.add_parser("serve", help="local web UI")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--no-open", action="store_true",
                    help="do not open a browser window")
    sv.add_argument("--no-reload", action="store_true", help="do not restart the dashboard after code changes")
    sv.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    sv.set_defaults(func=cmd_serve)

    bd = sub.add_parser("boards", help="board discovery: find companies' own job boards (list links, venture "
                                       "portfolio boards, Common Crawl, Hacker News, funding news), read each once, "
                                       "register the ones with U.S. entry-level work into sources_discovered.yaml")
    bd.add_argument("action", nargs="?", choices=["status", "run", "probe", "register", "recheck", "list", "reject"],
                    default="status")
    bd.add_argument("--source", help="run: comma list of lists,getro,consider,cc,hn,funding (default all)")
    bd.add_argument("--no-probe", action="store_true", help="run: find only")
    bd.add_argument("--no-register", action="store_true", help="run: find and read, register nothing")
    bd.add_argument("--limit", type=int, default=40, help="probe: boards to read; list: rows to show")
    bd.add_argument("--max", type=int, help="register: at most this many now (default: the weekly cap)")
    bd.add_argument("--dry-run", action="store_true", help="register: show what would be written")
    bd.add_argument("--verdict", help="list: only this verdict (fits, no_fit, registered, known, new, ...)")
    bd.add_argument("--platform", help="list/reject: the hiring system; probe: read only that system's boards")
    bd.add_argument("--slug", help="reject: the board's slug")
    bd.set_defaults(func=cmd_boards)

    s = sub.add_parser("stats"); s.set_defaults(func=cmd_stats)
    r = sub.add_parser("sources"); r.set_defaults(func=cmd_sources)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
