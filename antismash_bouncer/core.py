"""Core application logic"""
import asyncio
from typing import cast

from aiostandalone import StandaloneApplication
from antismash_models.job import AsyncJob as Job
from redis.asyncio import Redis


async def bounce(app: StandaloneApplication):
    """ Bounce jobs from the waitlist to the main queue """
    conf: RunConfig = app['run_conf']
    db: Redis = app['engine']

    while True:
        await process_waitlists(app, conf, db)
        await asyncio.sleep(conf.interval)


async def process_waitlists(app: StandaloneApplication, conf: "RunConfig", db: Redis):
    """ Process the wait lists """
    waitlists = cast(list[str], await db.keys(f'{conf.prefix}*'))
    for wl in waitlists:
        identifier = wl.removeprefix(conf.prefix)

        job_id = cast(str | None, await db.lindex(wl, -1))
        if not job_id:
            continue

        try:
            job = await Job(db, job_id).fetch()
        except ValueError as err:
            app.logger.error("Dropping unreadable job %s from waitlist %s: %s", job_id, wl, err)
            await db.lrem(wl, -1, job_id)
            continue

        if not job.target_queues:
            app.logger.error("Job %s on waitlist %s has no target queue", job_id, wl)
            job.state = "failed"
            job.status = "failed: No target queue set"
            await move_job(db, job, wl, "jobs:failed")
        queue = job.target_queues.pop()

        # if the target queue has more than max_target_jobs, don't move job back
        target_queue_len = await db.llen(queue)
        if target_queue_len > conf.max_target_jobs:
            app.logger.debug("Target queue has %s jobs, not moving waitlisted job", target_queue_len)
            continue

        count = await count_identifiers_in_queue(db, identifier, queue)
        if count < conf.max_jobs:
            job.state = "queued"
            job.status = "pending"
            job.trace.append(conf.name)
            await move_job(db, job, wl, queue)
            app.logger.debug("Admitting job %s from waitlist %s", job.job_id, wl)
        else:
            app.logger.debug("%s has too many jobs in queue to admit %s", identifier, job.job_id)


async def move_job(db: Redis, job: Job, source: str, target: str) -> None:
    """Save the job and move it to another queue in a single transaction"""
    async with db.pipeline(transaction=True) as pipe:
        pipe.hset(f"job:{job.job_id}", mapping=dict(job.to_dict().items()))
        pipe.lrem(source, -1, job.job_id)
        pipe.lpush(target, job.job_id)
        await pipe.execute()


async def count_identifiers_in_queue(db: Redis, identifier: str, queue: str):
    """Count how many jobs in the queue have the given identifier"""
    count = 0
    for job_id in cast(list[str], await db.lrange(queue, 0, -1)):
        job = Job(db, job_id)
        await job.fetch()
        if job.email == identifier or job.ip_addr == identifier:
            count += 1

    return count


class RunConfig:
    __slots__ = [
        'interval',
        'max_jobs',
        'max_target_jobs',
        'name',
        'prefix',
    ]
    interval: int
    max_jobs: int
    max_target_jobs: int
    name: str
    prefix: str

    def __init__(self, **kwargs):
        for arg in self.__slots__:
            setattr(self, arg, kwargs[arg])

    @classmethod
    def from_argparse(cls, args):
        kwargs = {}
        for arg in cls.__slots__:
            kwargs[arg] = args.__getattribute__(arg)

        return cls(**kwargs)
