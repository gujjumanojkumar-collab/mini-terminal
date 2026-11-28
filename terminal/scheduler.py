"""Run all free-data jobs on an IST schedule:  python -m terminal.scheduler

Run this on your own PC or an Indian VPS, not on Vercel: NSE blocks many cloud IPs,
and serverless functions cannot run a long-lived scheduler.
"""
from __future__ import annotations

import logging

from apscheduler.schedulers.blocking import BlockingScheduler

from . import jobs
from .config import get_settings


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    s = get_settings()
    sched = BlockingScheduler(timezone="Asia/Kolkata", job_defaults={"coalesce": True, "misfire_grace_time": 3600})
    wk = "mon-fri"
    # filings arrive all day and often after 15:30
    sched.add_job(jobs.refresh_filings, "cron", day_of_week=wk, hour="8-22", minute="*/20", args=[s], id="filings")
    sched.add_job(jobs.refresh_corporate_actions, "cron", day_of_week=wk, hour="7,13,19", minute=5, args=[s], id="actions")
    # post-market: bhavcopy + delivery %, bulk/block deals, FII/DII, insider trades (files land ~18:00-20:00)
    sched.add_job(jobs.post_market, "cron", day_of_week=wk, hour=18, minute=35, args=[s], id="postmarket")
    sched.add_job(jobs.post_market, "cron", day_of_week=wk, hour=20, minute=35, args=[s], id="postmarket_retry")
    # Jarvis Filing & Dividend Scanner: 3-bullet summaries for the morning briefing
    from agents import scanner

    sched.add_job(scanner.run, "cron", day_of_week=wk, hour=18, minute=50, args=[s], id="jarvis_scanner")
    sched.add_job(jobs.load_adjusted, "cron", day_of_week=wk, hour=21, minute=15, args=[s], kwargs={"years": 1}, id="adjusted")
    sched.add_job(jobs.refresh_macro, "cron", hour=9, minute=10, args=[s], id="macro")
    sched.add_job(jobs.daily_alerts, "cron", day_of_week=wk, hour=8, minute=30, args=[s], id="alerts")
    logging.info("Scheduler started: %s", [j.id for j in sched.get_jobs()])
    sched.start()


if __name__ == "__main__":
    main()
