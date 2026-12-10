"""Reproducible hourly rotation; static queries, no model-generated search text."""
def select_queries(source, current):
    pool=source.queries
    if not pool:
        return []
    size=min(len(pool),source.queries_per_run or len(pool))
    if size==len(pool):
        return list(enumerate(pool))
    hour=int(current.timestamp())//3600
    start=(hour*size+source.rotation_offset)%len(pool)
    return [((start+i)%len(pool),pool[(start+i)%len(pool)]) for i in range(size)]
