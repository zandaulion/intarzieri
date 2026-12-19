"""Romanian train delay API.

One upstream surface: per-train itineraries, fetched only for trains somebody
is watching, grouped so N subscribers to one train cost one fetch. The live
map endpoint was dropped -- it pulled 1.7 MB per call for data the itinerary
already carries more precisely, and nothing in the app used it.

Trip subscriptions turn those itineraries into Web Push notifications for
departure, delay changes and arrival.
"""
from __future__ import annotations

import secrets
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta

import httpx
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import ORJSONResponse

import accounts
import limits
import ops
import push
import route as R
import timetable
import trips

WATCH_SECONDS = int(os.getenv("WATCH_SECONDS", "180"))
ROUTE_TTL = int(os.getenv("ROUTE_TTL", "60"))
# Someone waiting on a search will not sit through the background timeout.
ROUTE_TIMEOUT = float(os.getenv("ROUTE_TIMEOUT", "12"))
# After this many consecutive failures, stop trying for a while: when the
# source is down every request otherwise costs a full timeout, and with two
# candidate runs that is twice over.
BREAKER_FAILS = int(os.getenv("BREAKER_FAILS", "3"))
BREAKER_COOLDOWN = int(os.getenv("BREAKER_COOLDOWN", "60"))
# Ceiling for the watcher's backoff. A source that has been unreachable for
# an hour is not going to be fixed by asking every five minutes, and that
# knocking is what gets an address blocked in the first place.
BACKOFF_MAX = int(os.getenv("BACKOFF_MAX_SECONDS", "1800"))
UPSTREAM_TIMEOUT = float(os.getenv("UPSTREAM_TIMEOUT", "45"))
USER_AGENT = os.getenv(
    "USER_AGENT",
    "a1-train-tracker/1.0 (personal self-hosted dashboard; low-rate polling)",
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("trains")


class UpstreamDown(Exception):
    """The circuit breaker is open and there is no cached copy to serve."""

class RouteCache:
    """Short-lived cache in front of the itinerary endpoint.

    Each fetch is a GET (for the antiforgery token) plus a POST, and the token
    is bound to a cookie, so the two must not interleave -- hence the lock.

    Also holds the circuit breaker. When CFR's network goes away entirely --
    as it can, the whole 193.230.156.0/24 at once -- every lookup would
    otherwise block for the full timeout before failing, and a search that
    considers two candidate runs would do it twice.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._entries: dict[tuple[str, str], tuple[float, R.Route]] = {}
        self.failures = 0
        self._open_until = 0.0

    @property
    def tripped(self) -> bool:
        return asyncio.get_running_loop().time() < self._open_until

    def _record(self, ok: bool) -> None:
        if ok:
            was_down = self.failures >= BREAKER_FAILS
            self.failures = 0
            self._open_until = 0.0
            if was_down:
                ops.fire(ops.upstream.set(True))
            return
        self.failures += 1
        if self.failures >= BREAKER_FAILS:
            self._open_until = asyncio.get_running_loop().time() + BREAKER_COOLDOWN
            ops.fire(ops.upstream.set(
                False, f"{self.failures} încercări eșuate la rând."))

    async def get(
        self,
        client: httpx.AsyncClient,
        number: str,
        when: date,
        timeout: float | None = None,
        gate=None,
    ) -> R.Route:
        key = (number, when.isoformat())
        now = asyncio.get_running_loop().time()
        hit = self._entries.get(key)
        if hit and now - hit[0] < ROUTE_TTL:
            return hit[1]

        # Source is known-down: hand back whatever we have rather than making
        # the caller wait to be told the same thing.
        if self.tripped:
            if hit:
                log.info("upstream down; serving stale route for %s", number)
                return hit[1]
            raise UpstreamDown()

        async with self._lock:
            now = asyncio.get_running_loop().time()
            hit = self._entries.get(key)
            if hit and now - hit[0] < ROUTE_TTL:
                return hit[1]
            # Charged here and nowhere else: a cache hit costs nothing, and a
            # request refused for budget must not also burn the caller's quota
            # further down.
            if gate is not None:
                gate()
            try:
                rt = await asyncio.wait_for(
                    R.fetch_route(client, number, when),
                    timeout=timeout or ROUTE_TIMEOUT,
                )
            except (httpx.HTTPError, asyncio.TimeoutError):
                self._record(False)
                if hit:
                    log.info("fetch failed; serving stale route for %s", number)
                    return hit[1]
                raise
            except ValueError:
                # A train that simply does not run is not an outage.
                raise
            self._record(True)
            self._entries[key] = (now, rt)
            if len(self._entries) > 200:
                oldest = sorted(self._entries.items(), key=lambda kv: kv[1][0])[:50]
                for k, _ in oldest:
                    self._entries.pop(k, None)
            return rt


routes = RouteCache()
_client: httpx.AsyncClient | None = None


def client() -> httpx.AsyncClient:
    assert _client is not None
    return _client


def backoff_delay(misses: int) -> int:
    """Seconds until the next pass after `misses` consecutive failed ones.

    Doubles from the normal interval and caps at BACKOFF_MAX; 0 misses is the
    normal interval, so a healthy server is unaffected.
    """
    if misses <= 0:
        return WATCH_SECONDS
    return min(WATCH_SECONDS * (2 ** min(misses - 1, 16)), BACKOFF_MAX)


RELAY_CHECK_SECONDS = int(os.getenv("RELAY_CHECK_SECONDS", "120"))
# The extension asks for work every ~20 s, or after a lookup of up to ~45 s.
RELAY_STALE_SECONDS = int(os.getenv("RELAY_STALE_SECONDS", "150"))


async def relay_health() -> tuple[bool, str]:
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(R.RELAY_URL + "/health",
                            headers={"X-Relay-Token": R.RELAY_TOKEN})
            r.raise_for_status()
            h = r.json()
    except Exception as exc:  # noqa: BLE001
        return False, f"Serverul releului sau tunelul SSH nu răspunde ({type(exc).__name__})."
    seen = h.get("extension_seen_seconds_ago")
    if seen is None or seen > RELAY_STALE_SECONDS:
        when = "niciodată" if seen is None else f"acum {seen // 60} min"
        return False, (f"Extensia din Chrome nu a mai cerut de lucru ({when}). "
                       "Chrome e închis sau extensia e oprită.")
    return True, ""


async def relay_watcher() -> None:
    """Alerts when lookups could not go through the browser relay.

    Checked on its own clock rather than only when a train is due, so a
    Chrome that closed overnight is reported before the morning's trip.
    Two bad checks in a row before alerting: restarting the relay or
    reloading the extension takes a few seconds and is not news.
    """
    bad = 0
    while True:
        ok, detail = await relay_health()
        app.state.relay_ok = ok
        bad = 0 if ok else bad + 1
        if ok:
            await ops.relay.set(True)
        elif bad >= 2:
            await ops.relay.set(False, detail)
        await asyncio.sleep(RELAY_CHECK_SECONDS)


async def watcher() -> None:
    """Drives trip notifications. Sleeps cheaply when nobody is watching."""
    misses = 0
    while True:
        try:
            result = await trips.watch_once(
                client(),
                fetch=lambda number, when: routes.get(client(), number, when),
            )
            if result["polled"] or result["events_sent"]:
                log.info("watch pass: %s", result)
            app.state.last_watch = result
            # Every watched train failing means the source, not the train.
            # A pass with nothing due teaches us nothing either way, so it
            # neither counts against us nor clears an existing backoff.
            if result["polled"]:
                if result["errors"] >= result["polled"]:
                    misses += 1
                    await ops.upstream.set(
                        False,
                        f"{result['errors']} trenuri urmărite, niciunul accesibil.",
                    )
                else:
                    misses = 0
                    await ops.upstream.set(True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            misses += 1
            log.warning("watch pass failed: %s", exc)

        delay = backoff_delay(misses)
        app.state.next_pass_seconds = delay
        app.state.consecutive_misses = misses
        if misses:
            log.info("backing off after %d failed pass(es): next in %ds", misses, delay)
        await asyncio.sleep(delay)


# --------------------------------------------------------------------------
# access control
# --------------------------------------------------------------------------
async def current_device(request: Request) -> dict:
    """Every device-facing endpoint hangs off this.

    Identity is a random token in an HttpOnly cookie, issued when an invite is
    redeemed -- there are no accounts to log into.
    """
    token = request.cookies.get(accounts.COOKIE_NAME)
    device = await accounts.device_by_token(token) if token else None
    if not device:
        raise HTTPException(
            401, "Acest dispozitiv nu este înregistrat. Ai nevoie de o invitație."
        )
    return device


async def admin_only(x_admin_token: str | None = Header(None)) -> None:
    """Admin access, proved by a shared secret rather than asserted by a header.

    This was ``X-Admin: 1`` -- a constant any caller could set. It was not
    reachable from outside, because the public listener strips it and the
    listener that injects it is bound to the tailnet, but that left the whole
    admin surface resting on two lines of proxy configuration with nothing
    behind them: anything reaching the port directly was admin.

    Now the proxy passes a secret this process also knows, so being on the
    right listener is no longer the same as being trusted.

    Fails closed. A missing ADMIN_TOKEN means no, because treating an
    unconfigured server as an open one is how a gate like this quietly stops
    working. Compared with compare_digest so the answer takes the same time
    whatever the guess.
    """
    expected = (os.environ.get("ADMIN_TOKEN") or "").strip()
    if not expected or not secrets.compare_digest(x_admin_token or "", expected):
        raise HTTPException(404, "Not Found")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _client
    adopted = trips.init()
    # A device that predates cookie identity has no way to prove who it is.
    # Mint a one-shot invite that binds it back to its existing trips, and
    # log the code -- it is only reachable from the server console.
    for device_id in adopted:
        code = await accounts.create_invite("adopted", adopt_id=device_id)
        log.warning(
            "ADOPTION INVITE for pre-existing device %s: %s "
            "(redeem from that browser to keep its trips)",
            device_id, code,
        )
    app.state.last_watch = None
    app.state.consecutive_misses = 0
    app.state.next_pass_seconds = WATCH_SECONDS
    _client = httpx.AsyncClient(
        follow_redirects=True,
        timeout=UPSTREAM_TIMEOUT,
        headers={"User-Agent": USER_AGENT},
    )
    task = asyncio.create_task(watcher())
    relay_task = asyncio.create_task(relay_watcher()) if R.RELAY_URL else None
    # Station search reads CFR's published timetable, not InfoFer; it is
    # built on first start and checked for a newer file once a day.
    timetable_task = asyncio.create_task(timetable.keep_fresh(USER_AGENT))
    ops.fire(ops.send("Serviciul a pornit.", title=f"{ops.APP_NAME}: pornit",
                      tags="arrow_up", priority="low"))
    try:
        yield
    finally:
        task.cancel()
        timetable_task.cancel()
        if relay_task:
            relay_task.cancel()
        await _client.aclose()


app = FastAPI(title="RO Train Delays", default_response_class=ORJSONResponse, lifespan=lifespan)


@app.get("/api/health")
async def health():
    return {
        "ok": not routes.tripped,
        "last_watch": getattr(app.state, "last_watch", None),
        "upstream_failures": routes.failures,
        "upstream_down": routes.tripped,
        "watch_seconds": WATCH_SECONDS,
        **limits.snapshot(),
        "consecutive_misses": getattr(app.state, "consecutive_misses", 0),
        "next_pass_seconds": getattr(app.state, "next_pass_seconds", WATCH_SECONDS),
        "timetable": timetable.info(),
        "relay_ok": getattr(app.state, "relay_ok", None) if R.RELAY_URL else None,
    }


# --------------------------------------------------------------------------
# search by stations -- answered from the published timetable, no CFR request
# --------------------------------------------------------------------------
TIMETABLE_LOADING = ("Mersul trenurilor se încarcă după o actualizare. "
                     "Încearcă din nou peste un minut.")


@app.get("/api/stations")
async def station_suggestions(
    q: str = Query("", max_length=60), device: dict = Depends(current_device)
):
    try:
        return {"stations": timetable.stations(q)}
    except timetable.NotReady:
        raise HTTPException(503, TIMETABLE_LOADING)


@app.get("/api/search")
async def search_by_stations(
    origin: int = Query(..., alias="from"),
    destination: int = Query(..., alias="to"),
    when: str | None = Query(None, alias="date"),
    device: dict = Depends(current_device),
):
    try:
        day = date.fromisoformat(when) if when else datetime.now(R.RO).date()
    except ValueError:
        raise HTTPException(400, "Data trebuie să fie în formatul AAAA-LL-ZZ.")
    try:
        a, b = timetable.station(origin), timetable.station(destination)
        if not a or not b:
            raise HTTPException(404, "Nu cunosc una dintre stații. Alege-o din listă.")
        if a["code"] == b["code"]:
            raise HTTPException(400, "Stația de plecare și cea de sosire trebuie să difere.")
        meta = timetable.info() or {}
        valid_to = meta.get("valid_to", "")
        if valid_to and day.strftime("%Y%m%d") > valid_to:
            last = datetime.strptime(valid_to, "%Y%m%d").strftime("%d.%m.%Y")
            raise HTTPException(
                404,
                f"Mersul trenurilor publicat acoperă zilele până la {last}. "
                "Cel pentru anul următor apare de obicei la începutul lui decembrie.",
            )
        found = timetable.search(a["code"], b["code"], day)
    except timetable.NotReady:
        raise HTTPException(503, TIMETABLE_LOADING)
    return {"date": day.isoformat(), "from": a, "to": b, "trains": found}


# --------------------------------------------------------------------------
# itinerary + trip subscriptions
# --------------------------------------------------------------------------
def _edges(rt: R.Route) -> tuple[datetime | None, datetime | None]:
    """First departure and last arrival of a run, as real expected times."""
    b = rt.default
    start = R.parse_ro_date(rt.date)
    first, last = b.stops[0], b.stops[-1]
    dep = R.actual_dt(
        start,
        first.dep_scheduled or first.arr_scheduled,
        first.dep_delay if first.dep_scheduled else first.arr_delay,
        first.dep_day_offset if first.dep_scheduled else first.arr_day_offset,
    )
    arr = R.actual_dt(
        start,
        last.arr_scheduled or last.dep_scheduled,
        last.arr_delay if last.arr_scheduled else last.dep_delay,
        last.arr_day_offset if last.arr_scheduled else last.dep_day_offset,
    )
    return dep, arr


async def _pick_run(number: str, day: date, gate=None) -> tuple[R.Route, list[dict]]:
    """Choose which day's run the user most likely means.

    An overnight train that left yesterday evening is still running this
    morning, while today's run of the same number has not departed yet.
    Defaulting to today would offer tonight's train to someone sitting on the
    one currently in motion -- so when today's run is still in the future,
    check whether yesterday's is out there and prefer it.
    """
    today_rt = await routes.get(client(), number, day, gate=gate)
    now = datetime.now(R.RO)
    runs = [{"date": day.isoformat(), "in_progress": False}]

    dep, arr = _edges(today_rt)
    if arr and now >= arr:
        # Today's run is over; nobody looks up a finished train to watch it.
        # Offer the next one, and fall back to today's if it does not run.
        if routes.tripped:
            return today_rt, []
        try:
            return await routes.get(client(), number, day + timedelta(days=1), gate=gate), []
        except Exception:                        # noqa: BLE001 - not every train runs daily
            return today_rt, []
    if not dep or now >= dep:
        return today_rt, []                      # already under way; no ambiguity

    if routes.tripped:                           # source is down; do not wait twice
        return today_rt, []
    prev = day - timedelta(days=1)
    try:
        prev_rt = await routes.get(client(), number, prev, gate=gate)
    except Exception:                            # noqa: BLE001 - not every train ran
        return today_rt, []

    p_dep, p_arr = _edges(prev_rt)
    if not (p_arr and p_dep and p_dep <= now < p_arr):
        return today_rt, []

    runs.insert(0, {"date": prev.isoformat(), "in_progress": True})
    return prev_rt, runs


@app.get("/api/route/{number}")
async def train_route(
    number: str,
    when: str | None = Query(None, alias="date"),
    device: dict = Depends(current_device),
):
    """The station list for one train, with live per-station delays."""
    try:
        day = date.fromisoformat(when) if when else datetime.now(R.RO).date()
    except ValueError:
        raise HTTPException(400, "Data trebuie să fie în formatul AAAA-LL-ZZ.")

    gate = lambda: limits.take_lookup(device["id"])  # noqa: E731
    runs: list[dict] = []
    try:
        if when:
            rt = await routes.get(client(), number, day, gate=gate)
        else:
            rt, runs = await _pick_run(number, day, gate=gate)
    except limits.RateLimited as exc:
        raise HTTPException(
            429,
            "Prea multe căutări într-un timp scurt. "
            f"Încearcă din nou în {exc.retry_after // 60 + 1} minute.",
            headers={"Retry-After": str(exc.retry_after)},
        )
    except ValueError as exc:
        log.info("route %s/%s unavailable: %s", number, day, exc)
        raise HTTPException(
            404,
            "Nu am găsit traseul acestui tren. "
            "Verifică numărul sau poate nu circulă în ziua aleasă.",
        )
    except (UpstreamDown, asyncio.TimeoutError, httpx.HTTPError) as exc:
        log.warning("upstream unavailable for %s: %r", number, exc)
        raise HTTPException(
            503,
            "Mersul trenurilor nu răspunde momentan. "
            "Nu este o problemă a acestui tren — încearcă din nou în câteva minute.",
        )

    start = R.parse_ro_date(rt.date)

    def shape_branch(b: R.Branch) -> dict:
        stops = []
        for st in b.stops:
            d = st.dict()
            arr = R.actual_dt(start, st.arr_scheduled, st.arr_delay, st.arr_day_offset)
            dep = R.actual_dt(start, st.dep_scheduled, st.dep_delay, st.dep_day_offset)
            d["arr_expected"] = arr.isoformat() if arr else None
            d["dep_expected"] = dep.isoformat() if dep else None
            stops.append(d)
        return {
            "code": b.code,
            "name": b.name,
            "is_default": b.is_default,
            "summary_delay": b.summary_delay,
            "reported_at": b.reported_at,
            "measured_at": b.measured_at,
            "measured_kind": b.measured_kind,
            "position_note": b.position_note,
            "between": b.between,
            "stops": stops,
        }

    return {
        "number": rt.number,
        "category": rt.category,
        "run_date": start.isoformat(),
        # Populated only when the same number has two plausible runs today --
        # an overnight service still under way plus tonight's departure.
        "runs": runs,
        # A train may be published as several variants of the same run; the
        # default one is what InfoFer shows first.
        "branches": [shape_branch(b) for b in rt.branches],
    }


@app.get("/api/vapid")
async def vapid_key(device: dict = Depends(current_device)):
    return {"publicKey": push.vapid.public_key}


@app.post("/api/trips")
async def create_trip(
    payload: dict = Body(...), device: dict = Depends(current_device)
):
    sub = payload.get("subscription") or {}
    if sub and (not sub.get("endpoint") or not (sub.get("keys") or {}).get("auth")):
        raise HTTPException(400, "Abonarea la notificări este incompletă.")

    number = str(payload.get("number") or "").strip()
    from_slug = payload.get("from_slug")
    to_slug = payload.get("to_slug")
    if not number or not from_slug or not to_slug:
        raise HTTPException(400, "Lipsesc trenul sau stațiile.")
    if from_slug == to_slug:
        raise HTTPException(400, "Stația de plecare și cea de sosire trebuie să difere.")

    try:
        day = (
            date.fromisoformat(payload["run_date"])
            if payload.get("run_date")
            else datetime.now(R.RO).date()
        )
    except (ValueError, TypeError):
        raise HTTPException(400, "Data trebuie să fie în formatul AAAA-LL-ZZ.")

    try:
        limits.take_trip(device["id"])
        rt = await routes.get(
            client(), number, day, gate=lambda: limits.take_lookup(device["id"])
        )
    except limits.RateLimited as exc:
        raise HTTPException(
            429,
            "Prea multe curse adăugate într-un timp scurt. "
            f"Încearcă din nou în {exc.retry_after // 60 + 1} minute.",
            headers={"Retry-After": str(exc.retry_after)},
        )
    except ValueError as exc:
        log.info("route %s/%s unavailable: %s", number, day, exc)
        raise HTTPException(
            404,
            "Nu am găsit traseul acestui tren. "
            "Verifică numărul sau poate nu circulă în ziua aleasă.",
        )
    except (UpstreamDown, asyncio.TimeoutError, httpx.HTTPError) as exc:
        log.warning("upstream unavailable for %s: %r", number, exc)
        raise HTTPException(
            503,
            "Mersul trenurilor nu răspunde momentan. Încearcă din nou în câteva minute.",
        )

    branch = rt.branch_for(from_slug, to_slug)
    if branch is None:
        on_any = any(
            st.slug in (from_slug, to_slug) for b in rt.branches for st in b.stops
        )
        raise HTTPException(
            400,
            "Stația de sosire este înaintea celei de plecare."
            if on_any
            else "Stațiile alese nu sunt pe traseul acestui tren.",
        )

    index = {st.slug: i for i, st in enumerate(branch.stops)}
    start = R.parse_ro_date(rt.date)
    src = branch.stops[index[from_slug]]
    dst = branch.stops[index[to_slug]]
    dep_planned = R.actual_dt(start, src.dep_scheduled, 0, src.dep_day_offset)
    arr_planned = R.actual_dt(start, dst.arr_scheduled, 0, dst.arr_day_offset)

    arr_expected = R.actual_dt(start, dst.arr_scheduled, dst.arr_delay, dst.arr_day_offset)
    if arr_expected and datetime.now(R.RO) > arr_expected + timedelta(minutes=10):
        # Saving it would only create a trip that is finished on arrival and
        # never shows up in the list -- say so instead.
        raise HTTPException(
            400,
            f"Trenul din {start.strftime('%d.%m.%Y')} a ajuns deja la {dst.name}. "
            "Alege altă zi.",
        )

    try:
        trip_id = await trips.add_trip(
            device["id"],
            sub,
            {
                "number": rt.number,
                "run_date": start.isoformat(),
                "from_slug": from_slug,
                "from_name": src.name,
                "to_slug": to_slug,
                "to_name": dst.name,
                "dep_planned": dep_planned.isoformat() if dep_planned else None,
                "arr_planned": arr_planned.isoformat() if arr_planned else None,
                "branch_code": branch.code,
            },
        )
    except trips.TripLimitReached as exc:
        raise HTTPException(
            409,
            f"Poți urmări {exc.limit} trenuri simultan. "
            "Oprește unul înainte de a adăuga altul.",
        )

    await trips.prime(trip_id, rt)

    return {
        "id": trip_id,
        "number": rt.number,
        "category": rt.category,
        "run_date": start.isoformat(),
        "from_name": src.name,
        "to_name": dst.name,
        "dep_planned": dep_planned.isoformat() if dep_planned else None,
        "arr_planned": arr_planned.isoformat() if arr_planned else None,
    }


@app.get("/api/trips")
async def list_trips(device: dict = Depends(current_device)):
    return {
        "trips": await trips.list_trips(device["id"]),
        "active": await trips.count_active(device["id"]),
        "limit": trips.MAX_ACTIVE,
    }


@app.delete("/api/trips/{trip_id}")
async def remove_trip(trip_id: int, device: dict = Depends(current_device)):
    if not await trips.delete_trip(trip_id, device["id"]):
        raise HTTPException(404, "Nu există această cursă pe acest dispozitiv.")
    return {"deleted": trip_id}


@app.get("/api/me")
async def me(device: dict = Depends(current_device)):
    return {
        "device": {"id": device["id"], "label": device["label"]},
        "limit": trips.MAX_ACTIVE,
    }


@app.post("/api/push/subscribe")
async def push_subscribe(
    payload: dict = Body(...), device: dict = Depends(current_device)
):
    """Called on first subscribe and again from pushsubscriptionchange, so a
    rotated endpoint updates the device's row rather than orphaning it."""
    sub = payload.get("subscription") or {}
    if not sub.get("endpoint") or not (sub.get("keys") or {}).get("auth"):
        raise HTTPException(400, "Abonarea la notificări este incompletă.")
    await trips.save_subscription(device["id"], sub)
    return {"ok": True}


@app.post("/api/push/test")
async def push_test(
    payload: dict = Body(default={}), device: dict = Depends(current_device)
):
    sub = payload.get("subscription") or {}
    if sub.get("endpoint"):
        await trips.save_subscription(device["id"], sub)
    ok, status = await push.send(
        sub,
        {
            "title": "Notificările funcționează",
            "body": "Vei primi câte una când trenul pleacă, când se schimbă "
                    "întârzierea și când ajunge.",
            "tag": "test",
            "kind": "test",
        },
    )
    return {"delivered": ok, "status": status}


# --------------------------------------------------------------------------
# invites and devices
# --------------------------------------------------------------------------
@app.post("/api/invites/redeem")
async def redeem_invite(response: Response, payload: dict = Body(...)):
    """Deliberately POST-only.

    Chat apps fetch shared links to build previews. If opening the invite URL
    redeemed it, WhatsApp would burn the invite before the recipient ever
    tapped anything -- so redemption needs a real user action, and preview
    bots do not POST.
    """
    if accounts.throttled():
        raise HTTPException(429, "Prea multe încercări. Așteaptă un minut.")

    code = accounts.normalise_code(payload.get("code") or "")
    if not code:
        raise HTTPException(400, "Nu pare a fi un cod de invitație.")

    try:
        device_id, token = await accounts.redeem(code)
    except accounts.InviteError as exc:
        raise HTTPException(400, str(exc))

    response.set_cookie(
        accounts.COOKIE_NAME,
        token,
        max_age=accounts.COOKIE_MAX_AGE,
        httponly=True,
        secure=accounts.COOKIE_SECURE,
        samesite="lax",
        path="/",
    )
    log.info("device %s registered via invite", device_id)
    return {"ok": True, "device_id": device_id}


@app.get("/api/admin/devices", dependencies=[Depends(admin_only)])
async def admin_devices():
    return {"devices": await accounts.list_devices()}


@app.post("/api/admin/devices/{device_id}/revoke", dependencies=[Depends(admin_only)])
async def admin_revoke_device(device_id: int, payload: dict = Body(default={})):
    revoked = bool(payload.get("revoked", True))
    if not await accounts.set_revoked(device_id, revoked):
        raise HTTPException(404, "no such device")
    return {"id": device_id, "revoked": revoked}


@app.post("/api/admin/devices/{device_id}/label", dependencies=[Depends(admin_only)])
async def admin_label_device(device_id: int, payload: dict = Body(...)):
    label = (payload.get("label") or "").strip()[:60]
    if not await accounts.rename_device(device_id, label):
        raise HTTPException(404, "no such device")
    return {"id": device_id, "label": label}


@app.delete("/api/admin/devices/{device_id}", dependencies=[Depends(admin_only)])
async def admin_delete_device(device_id: int):
    """Deletes the device and, by cascade, its trips and push subscription."""
    if not await accounts.delete_device(device_id):
        raise HTTPException(404, "no such device")
    return {"deleted": device_id}


@app.post("/api/admin/devices/prune", dependencies=[Depends(admin_only)])
async def admin_prune_devices():
    return {"deleted": await accounts.prune_devices()}


@app.get("/api/admin/invites", dependencies=[Depends(admin_only)])
async def admin_invites():
    base = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    invites = await accounts.list_invites()
    for i in invites:
        code = i.pop("code_plain", None)
        i["code"] = code
        i["url"] = f"{base}/i/{code}" if code and base else None
    return {
        "invites": invites,
        "ttl_days": accounts.INVITE_TTL.days,
        "rebind_minutes": int(accounts.INVITE_REBIND.total_seconds() // 60),
    }


@app.post("/api/admin/invites/prune", dependencies=[Depends(admin_only)])
async def admin_prune_invites():
    return {"deleted": await accounts.prune_invites()}


@app.post("/api/admin/invites", dependencies=[Depends(admin_only)])
async def admin_create_invite(payload: dict = Body(default={})):
    label = (payload.get("label") or "").strip()[:60] or None
    adopt_id = payload.get("adopt_id")
    code = await accounts.create_invite(label, adopt_id)
    base = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    return {
        "code": code,
        "url": f"{base}/i/{code}" if base else None,
        "expires_in_days": accounts.INVITE_TTL.days,
        "label": label,
    }


@app.post("/api/admin/invites/{invite_id}/revoke", dependencies=[Depends(admin_only)])
async def admin_revoke_invite(invite_id: int):
    if not await accounts.revoke_invite(invite_id):
        raise HTTPException(404, "no such unused invite")
    return {"revoked": invite_id}


# --------------------------------------------------------------------------
# sharing a watched trip
# --------------------------------------------------------------------------
@app.post("/api/trips/{trip_id}/share")
async def share_trip(trip_id: int, device: dict = Depends(current_device)):
    """Mint (or return) a link that lets other registered devices follow the
    same train and leg without repeating the search."""
    code = await trips.share_trip(trip_id, device["id"], accounts.new_invite_code())
    if not code:
        raise HTTPException(404, "Nu există această cursă pe acest dispozitiv.")
    base = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    return {"code": code, "url": f"{base}/s/{code}" if base else None}


@app.get("/api/share/{code}")
async def share_preview(code: str, device: dict = Depends(current_device)):
    """What a share link points at.

    Behind current_device deliberately: a share link is not a way into the
    app. It saves a registered user the search; it never replaces an invite.
    """
    trip = await trips.by_share(accounts.normalise_code(code) or code)
    if not trip:
        raise HTTPException(404, "Link-ul nu mai este valid.")
    existing = await trips.already_watching(
        device["id"], trip["number"], trip["run_date"],
        trip["from_slug"], trip["to_slug"],
    )
    return {
        "number": trip["number"],
        "run_date": trip["run_date"],
        "from_name": trip["from_name"],
        "to_name": trip["to_name"],
        "dep_planned": trip["dep_planned"],
        "arr_planned": trip["arr_planned"],
        "finished": not trip["active"],
        "already_following": existing is not None,
    }


@app.post("/api/share/{code}/follow")
async def share_follow(code: str, device: dict = Depends(current_device)):
    src = await trips.by_share(accounts.normalise_code(code) or code)
    if not src:
        raise HTTPException(404, "Link-ul nu mai este valid.")
    if not src["active"]:
        raise HTTPException(410, "Cursa s-a încheiat deja.")

    existing = await trips.already_watching(
        device["id"], src["number"], src["run_date"],
        src["from_slug"], src["to_slug"],
    )
    if existing:
        return {"id": existing, "already": True}

    try:
        trip_id = await trips.add_trip(
            device["id"],
            {},
            {
                "number": src["number"],
                "run_date": src["run_date"],
                "from_slug": src["from_slug"],
                "from_name": src["from_name"],
                "to_slug": src["to_slug"],
                "to_name": src["to_name"],
                "dep_planned": src["dep_planned"],
                "arr_planned": src["arr_planned"],
                "branch_code": src["branch_code"],
            },
        )
    except trips.TripLimitReached as exc:
        raise HTTPException(
            409,
            f"Poți urmări {exc.limit} trenuri simultan. "
            "Oprește unul înainte de a adăuga altul.",
        )

    # Adopt the train's current state so a follower who joins mid-journey is
    # not told it departed hours ago -- same rule as subscribing directly.
    try:
        rt = await routes.get(client(), src["number"], date.fromisoformat(src["run_date"]))
        await trips.prime(trip_id, rt)
    except Exception as exc:  # noqa: BLE001 - priming is best effort
        log.info("could not prime shared trip %s: %r", trip_id, exc)

    return {"id": trip_id, "already": False}
