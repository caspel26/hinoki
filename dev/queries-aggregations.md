# Aggregations and group by

Typed aggregations and `group_by`. Examples use the Billing models from [Define models](https://hinoki.caspel.dev/dev/models.md); [Query and write rows](https://hinoki.caspel.dev/dev/queries.md) covers reads.

## Typed aggregations and `group_by`

`QuerySet` provides `asum`, `aavg`, `amin`, `amax`, `aaggregate` and
`group_by(...)` (with sync twins `sum`, `avg`, `min`, `max`, `aggregate`):

<!-- doctest: skip reason="fragment: Item is defined outside this block" -->
```python
from hinoki.orm import Count, Max, Sum

total = await Item.all().asum("qty")
by_category = (
    await Item.all()
    .group_by("category")
    .order_by("-total_qty")
    .aaggregate(n=Count(), total_qty=Sum("qty"), max_price=Max("price"))
)
```

Results are coerced to typed Python values (`int`, `float`, `Decimal`,
`datetime`, `None`) rather than partial `Model` instances. Soft-delete scopes
still apply.

### Distinct values, days, hours and related columns

`Count(column, distinct=True)` counts each different value once. A `group_by`
key can also be a column across one forward relation, `TruncDay(column, tz=None)`,
or `TruncHour(column, tz=None)` on a `datetime` column:

<!-- doctest: skip reason="fragment: Rating is defined outside this block" -->
```python
from zoneinfo import ZoneInfo

from hinoki.orm import Count, TruncDay, TruncHour

by_plan = (
    await Rating.all()
    .group_by("user__plan")
    .aaggregate(voters=Count("user_id", distinct=True))
)
# [{"user__plan": "free", "voters": 12}, {"user__plan": "pro", "voters": 4}]

per_day = await (
    Rating.all()
    .group_by(TruncDay("created_at"))
    .order_by("created_at__day")
    .aaggregate(Count())
)
# [{"created_at__day": date(2026, 3, 1), "count": 3}, ...]

rome = ZoneInfo("Europe/Rome")
per_hour = await (
    Rating.all()
    .group_by(TruncHour("created_at", tz=rome))
    .order_by("created_at__hour")
    .aaggregate(Count())
)
# [{"created_at__hour": datetime(2026, 6, 2, 1, tzinfo=rome), "count": 1}, ...]
```

- `TruncDay` returns a `date` under `<column>__day`; `TruncHour` returns an
  aware `datetime` under `<column>__hour`. Only buckets that have rows appear.
  [Group by local day or hour](https://hinoki.caspel.dev/dev/queries-aggregations.md#group-by-local-day-or-hour) covers `tz`.
- A related key keeps the rows that have no related row, grouped under `None`.
  A soft-deleted related row counts as absent. Reverse and many-to-many
  relations, and paths through two relations, raise `FieldError`.
- Where `None` sorts in `order_by` depends on the database: PostgreSQL puts it
  last in ascending order, SQLite, MySQL and MariaDB put it first.
- Without an alias, a distinct count is named `<column>__count_distinct`. Only
  `Count` takes `distinct`, and SQLite refuses it on a `Decimal` column, which
  it stores as text.
- An aggregate cannot be named like a key, and a key's result name is limited
  to 63 characters. Both raise `FieldError`.

### Group by local day or hour

`TruncDay(column, tz=...)` and `TruncHour(column, tz=...)` group a `datetime`
column by the calendar day or the hour in a named IANA zone. Pass a
`ZoneInfo` from the standard library:

<!-- doctest: skip reason="needs PostgreSQL, run by tests/docsgroupbylocaltest.py" -->
```python
from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from hinoki.orm import Count, Model, TruncDay, TruncHour, uuid_pk


class Order(Model, table="orders"):
    id: UUID = uuid_pk()
    created_at: datetime


rome = ZoneInfo("Europe/Rome")

# inside an async operation or handler
per_day = await (
    Order.all()
    .group_by(TruncDay("created_at", tz=rome))
    .order_by("created_at__day")
    .aaggregate(Count())
)
# [{"created_at__day": date(2026, 3, 29), "count": 3}, ...]

per_hour = await (
    Order.all()
    .group_by(TruncHour("created_at", tz=rome))
    .order_by("created_at__hour")
    .aaggregate(Count())
)
# [{"created_at__hour": datetime(2026, 3, 29, 0, tzinfo=rome), "count": 1}, ...]
```

The bucket values are wall-clock values in that zone:

- `TruncDay` gives a `date`: the local calendar day.
- `TruncHour` gives an aware `datetime` whose `tzinfo` is the zone and whose
  `fold` is `0`: the local hour.
- On a spring-forward day (2026-03-29 in Rome) the day is one bucket of
  23 hours, and the skipped 02:00 hour has no bucket: a row at 01:30 UTC is
  counted under 03:00.
- On an autumn-fallback day (2026-10-25 in Rome) the day is one bucket of 25
  hours. The repeated 02:00 hour is one bucket that counts the rows of both
  occurrences, with `fold=0`.

The zone is set per key, and the backend decides what it accepts:

| Backend | `tz=None` or `ZoneInfo("UTC")` | Any other `ZoneInfo` |
| --- | --- | --- |
| PostgreSQL | UTC | Buckets in that zone, computed by PostgreSQL |
| SQLite, MySQL, MariaDB | UTC | `FieldError` before the query runs |

- `tz=None` means UTC. It does not fall back to `settings.timezone`.
- `tz` must be `None` or a named `ZoneInfo`, such as `ZoneInfo("Europe/Rome")`
  or `ZoneInfo("UTC")`. A `datetime.timezone` (including `datetime.UTC`), a zone
  name string or a `ZoneInfo` loaded from a file without a name raises
  `FieldError` when the key is created.
- The column must be a `datetime`. Timestamps are stored in UTC, so the buckets
  are computed from the stored UTC instant.
