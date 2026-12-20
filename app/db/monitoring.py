import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.monitoring import Gap, Tick, reconcile
from app.domain.mt5_time import from_broker_wall

DAY = 86400000


class Journal:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def expire(self, before: datetime) -> int:
        """Trim a contiguous prefix, never a hole, retaining the durable boundary."""
        async with self.sessions.begin() as db:
            state = (
                await db.execute(
                    text("SELECT * FROM monitor_stream ORDER BY generation DESC LIMIT 1 FOR UPDATE")
                )
            ).one()
            if not state.anchor:
                return 0
            args = dict(
                g=state.generation,
                first=state.first_seq,
                before=before,
                boundary=state.anchor[-1]["ms"],
            )
            removed = (
                await db.execute(
                    text("""
                WITH candidates AS (
                    SELECT seq,received_at,ms FROM monitor_tick
                    WHERE generation=:g AND seq>=:first ORDER BY seq LIMIT 5000
                ), cutoff AS (
                    SELECT coalesce(min(seq) FILTER (WHERE received_at>=:before
                        OR ms>=:boundary),max(seq)+1) AS stop FROM candidates
                )
                DELETE FROM monitor_tick WHERE generation=:g AND seq>=:first
                    AND seq<(SELECT stop FROM cutoff) RETURNING seq
            """),
                    args,
                )
            ).all()
            if removed:
                await db.execute(
                    text("""
                    UPDATE monitor_stream SET first_seq=first_seq+:n WHERE generation=:g
                """),
                    dict(n=len(removed), g=state.generation),
                )
            return len(removed)

    async def audit_window(self, generation: int) -> list[Tick]:
        # Overlap the last page to catch insertions between pages.
        async with self.sessions() as db:
            rows = (
                await db.scalars(
                    text("""
                SELECT payload FROM monitor_tick WHERE generation=:g AND ms >= (
                  SELECT ms FROM monitor_tick WHERE generation=:g AND seq=(
                    SELECT greatest(first_seq,audited_seq-25) FROM monitor_stream
                    WHERE generation=:g
                  )
                ) ORDER BY seq LIMIT 501
            """),
                    {"g": generation},
                )
            ).all()
            if len(rows) == 501:
                rows = [r for r in rows if r["ms"] < rows[-1]["ms"]]
            return [Tick.model_validate(r) for r in rows]

    async def verify_history(
        self, generation: int, expected: list[Tick], observed: list[Tick]
    ) -> None:
        if not expected or expected != observed:
            await self.mark("HISTORY_CHANGED", generation)
            raise Gap("HISTORY_CHANGED")
        async with self.sessions.begin() as db:
            last = expected[-1]
            await db.execute(
                text("""
                UPDATE monitor_stream SET audited_seq=greatest(audited_seq,(
                  SELECT seq FROM monitor_tick WHERE generation=:g AND ms=:ms AND ordinal=:n
                )) WHERE generation=:g AND gap IS DISTINCT FROM 'HISTORY_CHANGED'
            """),
                dict(g=generation, ms=last.ms, n=last.ordinal),
            )

    async def disconnected(self) -> None:
        async with self.sessions.begin() as db:
            await db.execute(
                text("""WITH changed AS (
                    UPDATE monitor_stream SET gap='TRANSPORT'
                    WHERE interested AND head>0 AND (gap IS NULL OR gap='BACKFILL')
                    AND generation=(SELECT max(generation) FROM monitor_stream)
                    RETURNING generation,head
                )
                INSERT INTO monitor_gap(generation,after_seq,reason)
                SELECT generation,head,'TRANSPORT' FROM changed""")
            )

    async def mark(self, reason: str, generation: int | None = None) -> None:
        async with self.sessions.begin() as db:
            await db.execute(
                text("""
              WITH changed AS (
                UPDATE monitor_stream SET gap=:reason
                WHERE generation=(SELECT max(generation) FROM monitor_stream)
                AND generation=coalesce(CAST(:generation AS bigint),generation)
                AND gap IS DISTINCT FROM 'HISTORY_CHANGED'
                AND gap IS DISTINCT FROM :reason
                RETURNING generation,head)
              INSERT INTO monitor_gap(generation,after_seq,reason)
              SELECT generation,head,:reason FROM changed
            """),
                {"reason": reason, "generation": generation},
            )

    async def ingest(
        self,
        generation: int,
        page: list[Tick],
        complete: bool,
        until: int,
        received: datetime,
        *,
        baseline: bool = False,
        interest_revision: int | None = None,
    ) -> int:
        try:
            async with self.sessions.begin() as db:
                state = (
                    await db.execute(
                        text(
                            "SELECT * FROM monitor_stream ORDER BY generation DESC LIMIT 1 "
                            "FOR UPDATE"
                        )
                    )
                ).one()
                if state.gap == "HISTORY_CHANGED":
                    raise Gap("HISTORY_CHANGED")
                if interest_revision is not None and (
                    not state.interested or state.interest_revision != interest_revision
                ):
                    raise Gap("INTEREST")
                if baseline and (state.head or not page or page[-1].ms != until):
                    raise Gap("BASELINE")
                if baseline:
                    # Keep every ordinal in the last group, never a warm-up transition.
                    page = [tick for tick in page if tick.ms == until]
                anchor = [Tick.model_validate(t) for t in state.anchor]
                fresh = reconcile(anchor, page, state.generation, generation, complete)
                if page[-1].ms > until:
                    raise Gap("ORDER")
                if anchor and page[0].ms < anchor[0].ms:
                    old = (
                        await db.scalars(
                            text("""
                      SELECT payload FROM monitor_tick WHERE generation=:g
                      AND ms>=:start AND ms<:end ORDER BY seq
                    """),
                            {"g": generation, "start": page[0].ms, "end": anchor[0].ms},
                        )
                    ).all()
                    if list(old) != [t.model_dump() for t in page if t.ms < anchor[0].ms]:
                        raise Gap("CONFLICT")
                day = state.partition_day
                values: list[dict[str, object]] = []
                for tick in fresh:
                    if tick.ms // DAY != day:
                        day = tick.ms // DAY
                        # Native ms always lands in exactly one partition. The stream
                        # lock serializes sequence allocation even across midnight.
                        await db.execute(
                            text(f"""CREATE TABLE IF NOT EXISTS monitor_tick_{day}
                            PARTITION OF monitor_tick FOR VALUES FROM ({day * DAY})
                            TO ({(day + 1) * DAY})""")
                        )
                    try:
                        event = from_broker_wall(datetime.fromtimestamp(tick.ms / 1000, UTC))
                    except (ValueError, OSError, OverflowError) as exc:
                        raise Gap("CLOCK") from exc
                    if event > received + timedelta(seconds=5):
                        raise Gap("CLOCK")
                    values.append(
                        dict(
                            g=generation,
                            s=state.head + len(values) + 1,
                            ms=tick.ms,
                            ordinal=tick.ordinal,
                            p=tick.model_dump_json(),
                            event=event,
                            received=received,
                        )
                    )
                if values:
                    await db.execute(
                        text("""INSERT INTO monitor_tick
                        (generation,seq,ms,ordinal,payload,event_time,received_at)
                        VALUES (:g,:s,:ms,:ordinal,CAST(:p AS jsonb),:event,:received)"""),
                        values,
                    )
                head = int(state.head) + len(values)
                last = [t.model_dump() for t in page if t.ms == page[-1].ms]
                await db.execute(
                    text("""UPDATE monitor_stream SET head=:head,
                    anchor=CAST(:anchor AS jsonb),partition_day=:day,
                    checked_at=clock_timestamp(),gap=:gap,
                    baseline_ms=CASE WHEN :baseline THEN :boundary ELSE baseline_ms END,
                    audited_seq=CASE WHEN :baseline THEN :head ELSE audited_seq END
                    WHERE generation=:g"""),
                    dict(
                        head=head,
                        baseline=baseline,
                        boundary=page[-1].ms,
                        anchor=json.dumps(last),
                        day=day,
                        g=generation,
                        gap=None if page[-1].ms == until else "BACKFILL",
                    ),
                )
            return head
        except Gap as exc:
            if str(exc) == "CONFLICT":
                # A proven mismatch of an already committed tuple is permanent,
                # whether found in a live inclusive resend or a PROBE audit.
                await self.mark("HISTORY_CHANGED", generation)
            else:
                await self.mark(str(exc), generation if str(exc) != "GENERATION" else None)
            raise
