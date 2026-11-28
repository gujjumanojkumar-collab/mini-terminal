"""Run all ingestion jobs on an IST schedule:  python -m terminal.scheduler"""
from __future__ import annotations

import logging

from apscheduler.schedulers.blocking import BlockingScheduler

from . import jobs
from .config import get_settings


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    s = get_settings()
    sched = BlockingScheduler(timezone="Asia/Kolkata")
    wk = "mon-fri"
    # filings arrive all day and often after 15:30; poll every 15 min from 08:00 to 22:00
    sched.add_job(jobs.refresh_filings, "cron", day_of_week=wk, hour="8-22", minute="*/15", args=[s], id="filings")
    sched.add_job(jobs.refresh_corporate_actions, "cron", day_of_week=wk, hour="7,13,19", minute=5, args=[s], id="actions")
    sched.add_job(jobs.load_prices, "cron", day_of_week=wk, hour=19, minute=10, args=[s], id="prices")
    sched.add_job(jobs.daily_alerts, "cron", day_of_week=wk, hour=8, minute=30, args=[s], id="alerts")
    logging.info("Scheduler started: %s", [j.id for j in sched.get_jobs()])
    sched.start()


if __name__ == "__main__":
    main()
