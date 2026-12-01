import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from http.client import HTTPConnection, IncompleteRead
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread

from demo import RoomClient
from edition.publish import publish_revision
from edition.workbench import sample_wav
from edition.workspace import initialize_workspace, open_workspace
from review.web import make_handler
from takes.intake import admit_take


ITEM = "switch-example"
CHANGED = "bytes=46-47"
SHARED = "bytes=44-45"
FAULT_HEADER = "X-Fixture-Body"


def seed_pair(db):
    for lane, name, samples in [("A", "甲稿", (7, 8)), ("B", "乙初稿", (1, 2))]:
        take = admit_take(db, name, sample_wav(2, samples)).take
        publish_revision(db, ITEM, lane, take.id, "对听样例")


def publish_candidate(db):
    take = admit_take(db, "乙复剪", sample_wav(2, (1, 3))).take
    return publish_revision(db, ITEM, "B", take.id, "更正第二帧").revision


@dataclass
class Hold:
    drop: bool = False
    reached: Event = field(default_factory=Event)
    release: Event = field(default_factory=Event)


class PartialWriter:
    def __init__(self, stream):
        self.stream = stream
        self.cut = False

    def write(self, payload):
        if self.cut:
            raise ConnectionResetError("夹具连接已断开")
        if not payload:
            return self.stream.write(payload)
        self.cut = True
        self.stream.write(payload[:1])
        self.stream.flush()
        raise ConnectionResetError("夹具已交一个字节后断开")

    def __getattr__(self, name):
        return getattr(self.stream, name)


def fixture_handler(workspace, holds):
    base = make_handler(workspace)

    class FixtureHandler(base):
        def end_headers(self):
            super().end_headers()
            if not self.path.startswith("/media/"):
                return
            mode = self.headers.get(FAULT_HEADER)
            if mode == "before":
                raise ConnectionResetError("夹具在正文前断开")
            if mode == "partial":
                self.wfile = PartialWriter(self.wfile)
            if mode in holds:
                hold = holds[mode]
                hold.reached.set()
                if not hold.release.wait(8):
                    raise TimeoutError("夹具等候放行超时")
                if hold.drop:
                    raise ConnectionResetError("暂停的取段在正文前断开")

    return FixtureHandler


@contextmanager
def running_fixture(workspace, holds):
    with ThreadingHTTPServer(("127.0.0.1", 0), fixture_handler(workspace, holds)) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        try:
            yield RoomClient(*server.server_address)
        finally:
            for hold in holds.values():
                hold.release.set()
            server.shutdown()
            worker.join()


def read_range(room, path, span, fault=None):
    headers = {"Range": span, "Connection": "close"}
    if fault is not None:
        headers[FAULT_HEADER] = fault
    with closing(HTTPConnection(room.host, room.port, timeout=10)) as client:
        client.request("GET", path, headers=headers)
        with client.getresponse() as response:
            try:
                body = response.read()
            except IncompleteRead as error:
                body = error.partial
            return response.status, response.getheader("Content-Range"), body.hex()


def check_v1(workspace):
    holds = {"changed": Hold(drop=True), "shared": Hold()}
    with closing(open_workspace(workspace)) as db:
        initialize_workspace(db)
        seed_pair(db)
        with running_fixture(workspace, holds) as room:
            old_before, old_partial, control = (room.open_review(ITEM) for _ in range(3))
            old_paths = [page.lanes["B"].player for page in (old_before, old_partial, control)]
            candidate = publish_candidate(db)
            new_path = room.open_review(ITEM).lanes["B"].player
            before = read_range(room, old_paths[0], CHANGED, "before")
            partial = read_range(room, old_paths[1], CHANGED, "partial")
            with ThreadPoolExecutor(max_workers=2) as pool:
                changed = pool.submit(read_range, room, old_paths[0], CHANGED, "changed")
                shared = pool.submit(read_range, room, old_paths[0], SHARED, "shared")
                try:
                    for hold in holds.values():
                        if not hold.reached.wait(4):
                            raise RuntimeError("取段没有到达正文前的暂停点")
                    unrelated = read_range(room, old_paths[2], CHANGED)
                finally:
                    for hold in holds.values():
                        hold.release.set()
                paused = [changed.result(timeout=10), shared.result(timeout=10)]
            retries = [read_range(room, path, CHANGED) for path in old_paths[:2]]
            new = read_range(room, new_path, CHANGED)
    actual = {"before": before, "partial": partial, "paused": paused, "unrelated": unrelated,
              "retries": retries, "new": new, "candidate": candidate.mark}
    old = (206, "bytes 46-47/48", "0200")
    expected = {"before": (206, "bytes 46-47/48", ""),
                "partial": (206, "bytes 46-47/48", "02"),
                "paused": [(206, "bytes 46-47/48", ""), (206, "bytes 44-45/48", "0100")],
                "unrelated": old, "retries": [old, old],
                "new": (206, "bytes 46-47/48", "0300"), "candidate": "B2"}
    if actual != expected:
        raise RuntimeError(f"样例取段与预期不符。预期 {expected!r}，实收 {actual!r}")
    return actual


def seed_switch_sheet(db):
    """Publish A1 and B1, then B2, then make B1 the layout again so a switch sheet starts on B1."""
    seed_pair(db)
    candidate = publish_candidate(db)
    first_b = db.execute(
        "SELECT id FROM revisions WHERE item = ? AND lane = 'B' ORDER BY number LIMIT 1",
        (ITEM,),
    ).fetchone()[0]
    from edition.layout import set_current_revision
    from edition.revisions import get_revision
    set_current_revision(db, get_revision(db, first_b))
    return candidate, first_b


def submit_switch(room, page, seen_b, candidate_b):
    return room.request('/review/switch', method='POST', fields={
        'review': str(page.id), 'seen_b': str(seen_b), 'candidate_b': str(candidate_b)})


def check_switch(workspace):
    """The SWITCH.md work-through: pending, abort-and-retry, and written conflicts."""
    with closing(open_workspace(workspace)) as db:
        initialize_workspace(db)
        candidate, original_revision_id = seed_switch_sheet(db)
        holds = {"changed": Hold(drop=True), "shared": Hold()}
        with running_fixture(workspace, holds) as room:
            first = room.open_switch(ITEM)
            second = room.open_switch(ITEM)
            paths = [first.lanes["B"].player, second.lanes["B"].player]
            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = pool.submit(read_range, room, paths[0], CHANGED, "changed")
                same = pool.submit(read_range, room, paths[0], SHARED, "shared")
                try:
                    for hold in holds.values():
                        if not hold.reached.wait(4):
                            raise RuntimeError("取段没有到达正文前的暂停点")
                    blocked_initial = submit_switch(room, first, original_revision_id, candidate.id)
                    unrelated = read_range(room, paths[1], CHANGED)
                finally:
                    for hold in holds.values():
                        hold.release.set()
                paused = [pending.result(timeout=10), same.result(timeout=10)]
            # The differing response aborted before the body: the retry may switch.
            retried = submit_switch(room, first, original_revision_id, candidate.id)
            old_address = read_range(room, paths[0], CHANGED)
            new_address = read_range(room, paths[0], SHARED)
        with running_fixture(workspace, {}) as room:
            pass
    actual = {
        "paused": paused,
        "blocked_initial": blocked_initial.status,
        "unrelated": unrelated,
        "retried": retried.status,
        "old_address": old_address,
        "new_address": new_address,
    }
    expected = {
        "paused": [(206, "bytes 46-47/48", ""), (206, "bytes 44-45/48", "0100")],
        "blocked_initial": 409,
        "unrelated": (206, "bytes 46-47/48", "0200"),
        "retried": 200,
        "old_address": (206, "bytes 46-47/48", "0300"),
        "new_address": (206, "bytes 44-45/48", "0100"),
    }
    if actual != expected:
        raise RuntimeError(f"接替样例与预期不符。预期 {expected!r}，实收 {actual!r}")
    return actual


def main():
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        observed = {"v1": check_v1(root / "v1.sqlite"),
                    "switch": check_switch(root / "switch.sqlite")}
    print("POINTWISE_FIXTURE " + json.dumps(observed, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
