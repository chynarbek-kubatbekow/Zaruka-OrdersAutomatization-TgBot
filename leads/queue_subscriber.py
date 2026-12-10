"""Private Vercel queue consumers; relay to current production configuration."""
import os
import httpx
from vercel.queue import subscribe


async def dispatch(path):
    try:
        base = os.environ["PUBLIC_BASE_URL"].rstrip("/")
        async with httpx.AsyncClient(timeout=52, trust_env=False, follow_redirects=False) as client:
            response = await client.post(base + path, headers={"Authorization": "Bearer " + os.environ["JOBS_SECRET"]})
            if response.status_code != 200:
                raise RuntimeError("scheduler_http_" + str(response.status_code))
    except Exception:
        raise RuntimeError("scheduler_dispatch_failed") from None


@subscribe(topic="zaruka-ticks", consumer_group="zaruka-clock", max_concurrency=1, max_attempts=8, retry_after=60)
async def on_tick(message: dict[str, int]):
    stamp=message.get('at')
    # Ignore half-hour messages retained from the previous schedule.
    if not isinstance(stamp,int) or isinstance(stamp,bool) or stamp%3600:
        return
    await dispatch(f"/api/jobs/leads/tick?at={stamp}")


@subscribe(topic="zaruka-workers", consumer_group="zaruka-processing", max_concurrency=2, max_attempts=8, retry_after=60)
async def on_work(message: dict[str, int]):
    await dispatch("/api/jobs/leads/work")
