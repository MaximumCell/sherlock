"""Live updates: notification parsing, the broker's filtering and queues, the SSE body and route."""
import json

from gateway import realtime
from gateway.realtime import Broker, Change, make_broker, parse_change, sse_stream

U1 = "00000000-0000-4000-8000-00000000000b"
U2 = "00000000-0000-4000-8000-00000000000c"
C1 = "11111111-1111-4111-8111-111111111111"
C2 = "22222222-2222-4222-8222-222222222222"


def note(table="jobs", type="UPDATE", id="j1", case_id=C1):
    return json.dumps({"table": table, "type": type, "id": id, "case_id": case_id})


class Rig:
    """A broker over fake loaders that count their calls."""

    def __init__(self, owners=None, rows=None):
        self.owners = owners or {C1: U1, C2: U2}
        self.rows = rows or {}
        self.row_loads = 0
        self.owner_loads = 0
        self.broker = Broker(self.load_row, self.owner)

    async def load_row(self, change):
        self.row_loads += 1
        return self.rows.get((change.table, change.id))

    async def owner(self, case_id):
        self.owner_loads += 1
        return self.owners.get(case_id)


def drain(sub):
    out = []
    while not sub.queue.empty():
        out.append(sub.queue.get_nowait())
    return out


def test_parse_change():
    assert parse_change(note()) == Change("jobs", "UPDATE", "j1", C1)
    assert parse_change(note(case_id=None)) == Change("jobs", "UPDATE", "j1", None)
    for bad in ("", "nope", "[]", "{}", note(table="users"), note(type="TRUNCATE"), note(id="")):
        assert parse_change(bad) is None


async def test_case_subscriber_gets_the_current_row_of_its_case_only():
    rig = Rig(rows={("jobs", "j1"): {"id": "j1", "status": "running"}})
    mine, other = rig.broker.subscribe(U1, C1), rig.broker.subscribe(U2, C2)
    await rig.broker.publish(parse_change(note()))
    (event,) = [json.loads(x) for x in drain(mine)]
    assert event == {"table": "jobs", "type": "UPDATE", "id": "j1", "row": {"id": "j1", "status": "running"}}
    assert drain(other) == []
    assert rig.row_loads == 1


async def test_delete_has_no_row_and_no_lookup():
    rig = Rig()
    sub = rig.broker.subscribe(U1, C1)
    await rig.broker.publish(parse_change(note(type="DELETE")))
    assert json.loads(drain(sub)[0]) == {"table": "jobs", "type": "DELETE", "id": "j1", "row": None}
    assert rig.row_loads == 0


async def test_an_event_whose_row_vanished_is_skipped():
    rig = Rig()                         # the loader finds nothing
    sub = rig.broker.subscribe(U1, C1)
    await rig.broker.publish(parse_change(note()))
    assert drain(sub) == []


async def test_row_is_loaded_once_for_many_subscribers():
    rig = Rig(rows={("raw_findings", "f1"): {"id": "f1"}})
    subs = [rig.broker.subscribe(U1, C1) for _ in range(3)]
    await rig.broker.publish(parse_change(note(table="raw_findings", id="f1")))
    assert all(len(drain(s)) == 1 for s in subs) and rig.row_loads == 1


async def test_list_subscriber_sees_only_its_own_cases_without_rows():
    rig = Rig()
    sub = rig.broker.subscribe(U1, None)
    await rig.broker.publish(parse_change(note(case_id=C1)))
    await rig.broker.publish(parse_change(note(case_id=C2, id="j2")))                       # someone else's
    await rig.broker.publish(parse_change(note(table="correlations", id="r1", case_id=C1)))
    await rig.broker.publish(parse_change(note(table="raw_findings", id="f1", case_id=C1)))  # not a list table
    await rig.broker.publish(parse_change(note(table="entities", id="e1", case_id=C1)))
    events = [json.loads(x) for x in drain(sub)]
    assert [(e["table"], e["id"], e["row"]) for e in events] == [("jobs", "j1", None), ("correlations", "r1", None)]
    assert rig.row_loads == 0
    assert rig.owner_loads == 2          # C1 once (cached), C2 once


async def test_list_subscriber_hears_about_a_deleted_case_it_owned():
    rig = Rig()
    sub = rig.broker.subscribe(U1, None)
    await rig.broker.publish(parse_change(note(table="cases", type="INSERT", id=C1)))
    rig.owners.pop(C1)                                  # the row is gone now
    await rig.broker.publish(parse_change(note(table="cases", type="DELETE", id=C1)))
    assert [json.loads(x)["type"] for x in drain(sub)] == ["INSERT", "DELETE"]
    # a delete of a case this process never saw is not delivered to anyone
    stranger = rig.broker.subscribe(U2, None)
    await rig.broker.publish(parse_change(note(table="cases", type="DELETE", id="33333333-3333-4333-8333-333333333333",
                                               case_id="33333333-3333-4333-8333-333333333333")))
    assert drain(stranger) == []


async def test_case_and_list_subscriptions_of_one_user_each_get_one_event():
    rig = Rig(rows={("cases", C1): {"id": C1}})
    case_sub, list_sub = rig.broker.subscribe(U1, C1), rig.broker.subscribe(U1, None)
    await rig.broker.publish(parse_change(note(table="cases", id=C1)))
    assert len(drain(case_sub)) == 1 and len(drain(list_sub)) == 1


async def test_no_subscribers_means_no_work():
    rig = Rig()
    await rig.broker.publish(parse_change(note()))
    assert rig.row_loads == rig.owner_loads == 0


async def test_slow_subscriber_drops_its_oldest_events(monkeypatch):
    monkeypatch.setattr(realtime, "QUEUE_SIZE", 3)
    rig = Rig(rows={("jobs", f"j{i}"): {"id": f"j{i}"} for i in range(6)})
    sub = rig.broker.subscribe(U1, C1)
    for i in range(6):
        await rig.broker.publish(parse_change(note(id=f"j{i}")))
    assert [json.loads(x)["id"] for x in drain(sub)] == ["j3", "j4", "j5"] and sub.dropped == 3


async def test_close_ends_streams_and_new_ones_start_closed():
    rig = Rig()
    sub = rig.broker.subscribe(U1, C1)
    rig.broker.close()
    assert drain(sub) == [None]
    late = rig.broker.subscribe(U1, C1)
    assert drain(late) == [None]


# ----------------------------------------------------------------------------- the SSE body
async def collect(gen, n):
    out = []
    async for chunk in gen:
        out.append(chunk)
        if len(out) >= n:
            break
    return out


async def test_stream_sends_events_pings_and_stops_on_shutdown():
    rig = Rig(rows={("jobs", "j1"): {"id": "j1"}})
    sub = rig.broker.subscribe(U1, C1)

    async def alive():
        return False

    gen = sse_stream(rig.broker, sub, alive, ping_s=0.05)
    assert await gen.__anext__() == ": connected\n\n"
    assert await gen.__anext__() == ": ping\n\n"                      # idle: a comment keeps the line open
    await rig.broker.publish(parse_change(note()))
    chunk = await gen.__anext__()
    assert chunk.startswith("data: ") and chunk.endswith("\n\n")
    assert json.loads(chunk[6:])["row"] == {"id": "j1"}
    rig.broker.close()
    rest = [c async for c in gen if not c.startswith(": ping")]
    assert rest == [] and rig.broker.subscribers == 0                 # finished and unsubscribed


async def test_stream_stops_when_the_client_goes_away():
    rig = Rig()
    sub = rig.broker.subscribe(U1, C1)

    async def gone():
        return True

    out = [c async for c in sse_stream(rig.broker, sub, gone, ping_s=0.02)]
    assert out == [": connected\n\n"] and rig.broker.subscribers == 0


async def test_closing_the_generator_unsubscribes():
    rig = Rig()
    sub = rig.broker.subscribe(U1, C1)

    async def alive():
        return False

    gen = sse_stream(rig.broker, sub, alive)
    await gen.__anext__()
    await gen.aclose()
    assert rig.broker.subscribers == 0


# ----------------------------------------------------------------------------- the route
def test_events_route_checks_access_and_arguments(client, make_case, as_anon, as_other):
    cid = make_case()["case"]["id"]
    assert client.get("/events").status_code == 401
    assert client.get("/events", headers=as_anon).status_code == 400
    assert client.get("/events", params={"case_id": cid}, headers=as_other).status_code == 404
    assert client.get("/events", params={"case_id": "junk"}, headers=as_anon).status_code == 404
    assert client.get("/events", params={"scope": "everything"}, headers=as_anon).status_code == 422


def test_events_route_streams_with_sse_headers_until_shutdown(client, make_case, as_anon):
    cid = make_case()["case"]["id"]
    client.app.state.broker.close()          # as at shutdown: the stream ends after its first comment
    with client.stream("GET", "/events", params={"case_id": cid}, headers=as_anon) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["cache-control"].startswith("no-cache")
        body = "".join(r.iter_text())
    assert body == ": connected\n\n"
    with client.stream("GET", "/events", params={"scope": "list"}, headers=as_anon) as r:
        assert r.status_code == 200


def test_events_route_delivers_what_the_broker_publishes(client, store, make_case, as_anon):
    import threading
    import time

    cid = make_case()["case"]["id"]
    job = store.list_jobs(cid)[0]
    broker = client.app.state.broker

    def feed():
        for _ in range(300):                 # wait until the route has subscribed
            if broker.subscribers:
                break
            time.sleep(0.01)
        client.portal.call(broker.publish, Change("jobs", "UPDATE", job["id"], cid))
        client.portal.call(broker.publish, Change("jobs", "UPDATE", job["id"], "44444444-4444-4444-8444-444444444444"))
        client.portal.call(broker.close)

    t = threading.Thread(target=feed)
    t.start()
    with client.stream("GET", "/events", params={"case_id": cid}, headers=as_anon) as r:
        body = "".join(r.iter_text())
    t.join()
    data = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    assert len(data) == 1                                        # the other case's event never arrives
    assert data[0]["table"] == "jobs" and data[0]["row"]["id"] == job["id"] and data[0]["row"]["case_id"] == cid


async def test_make_broker_reads_rows_and_owners_from_the_store(store, make_case):
    case = store.create_case([{"type": "username", "value": "x"}], owner_id=U1)
    store.upsert_entities(case["id"], [{"kind": "email", "value": "a@example.com"}])
    entity = store.list_entities(case["id"])[0]
    broker = make_broker(lambda: store)
    sub = broker.subscribe(U1, case["id"])
    await broker.publish(Change("cases", "UPDATE", case["id"], case["id"]))
    await broker.publish(Change("entities", "INSERT", entity["id"], case["id"]))
    events = [json.loads(x) for x in drain(sub)]
    assert [e["row"]["id"] for e in events] == [case["id"], entity["id"]]
    listing = broker.subscribe(U1, None)
    await broker.publish(Change("jobs", "INSERT", "j", case["id"]))
    assert len(drain(listing)) == 1
