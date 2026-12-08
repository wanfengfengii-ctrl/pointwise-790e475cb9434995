import argparse
from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
import os
from urllib.parse import urlencode

from desk.store import connect, transaction

DIAL_ID = "dial-1"


class LinkUnavailable(ConnectionError):
    pass


class LostReply(LinkUnavailable):
    pass


class DialConflict(ValueError):
    pass


class Dial:
    def __init__(self, db):
        self.db = db

    def initialize(self):
        with transaction(self.db, write=True):
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS dial_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    online INTEGER NOT NULL, paused INTEGER NOT NULL, drop_reply INTEGER NOT NULL
                )
            """)
            self.db.execute("INSERT OR IGNORE INTO dial_state VALUES (1, 1, 0, 0)")
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS dial_turns (seq INTEGER PRIMARY KEY, delta TEXT NOT NULL)
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS dial_commands (
                    operation TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL,
                    through INTEGER NOT NULL, paused INTEGER NOT NULL
                )
            """)

    def _state(self):
        return self.db.execute("SELECT * FROM dial_state WHERE id = 1").fetchone()

    def _through(self):
        return self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM dial_turns").fetchone()[0]

    def _require_link(self):
        state = self._state()
        if not state["online"]:
            raise LinkUnavailable("拨轮控制端断联")
        return state

    def observe(self):
        with transaction(self.db):
            state = self._require_link()
            return {"paused": bool(state["paused"]), "through": self._through()}

    def set_online(self, online):
        with transaction(self.db, write=True):
            self.db.execute("UPDATE dial_state SET online = ? WHERE id = 1", (int(online),))

    def drop_next_reply(self):
        with transaction(self.db, write=True):
            self.db.execute("UPDATE dial_state SET drop_reply = 1 WHERE id = 1")

    @staticmethod
    def _event(seq, delta):
        return {"dial": DIAL_ID, "event": f"turn-{seq}", "seq": seq, "delta": delta}

    def capture(self, delta):
        if type(delta) is not int:
            raise ValueError("增减量须为整数")
        with transaction(self.db, write=True):
            if self._state()["paused"]:
                raise DialConflict("拨轮已停拨")
            seq = self._through() + 1
            self.db.execute("INSERT INTO dial_turns VALUES (?, ?)", (seq, str(delta)))
        return self._event(seq, delta)

    def event(self, seq):
        row = self.db.execute("SELECT delta FROM dial_turns WHERE seq = ?", (seq,)).fetchone()
        if row is None:
            raise DialConflict(f"没有第 {seq} 拨")
        return self._event(seq, int(row["delta"]))

    def _receipt(self, operation):
        row = self.db.execute("SELECT * FROM dial_commands WHERE operation = ?", (operation,)).fetchone()
        if row is None:
            return None
        return {"operation": row["operation"], "kind": row["kind"],
                "through": row["through"], "paused": bool(row["paused"])}

    def receipt(self, operation):
        with transaction(self.db):
            self._require_link()
            return self._receipt(operation)

    def command(self, operation, kind):
        if not isinstance(operation, str) or not operation.strip():
            raise ValueError("控制操作号不能为空")
        if kind not in ("pause", "mark", "resume"):
            raise ValueError("未知拨轮控制动作")
        with transaction(self.db, write=True):
            state = self._require_link()
            prior = self._receipt(operation)
            if prior is not None:
                if prior["kind"] != kind:
                    raise DialConflict("控制操作号已用于另一动作")
                return prior
            through = self._through()
            paused = bool(state["paused"]) if kind == "mark" else kind == "pause"
            self.db.execute("UPDATE dial_state SET paused = ?, drop_reply = 0 WHERE id = 1", (int(paused),))
            self.db.execute("INSERT INTO dial_commands VALUES (?, ?, ?, ?)",
                            (operation, kind, through, int(paused)))
        if state["drop_reply"]:
            raise LostReply("拨轮已办理，确认回包丢失")
        return {"operation": operation, "kind": kind, "through": through, "paused": paused}


@contextmanager
def open_dial(database=None):
    if database is None:
        database = os.environ.get("POINTWISE_DIAL_DB", "dial.sqlite3")
    with closing(connect(database)) as db:
        yield Dial(db)


def deliver(event, port):
    with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as connection:
        connection.request("POST", "/dial/event", urlencode(event), {
            "Content-Type": "application/x-www-form-urlencoded",
        })
        response = connection.getresponse()
        return response.status, response.read().decode("utf-8")


def main():
    parser = argparse.ArgumentParser(description="灯光练习拨轮夹具")
    parser.add_argument("--database")
    commands = parser.add_subparsers(dest="action", required=True)
    for command in ("init", "state", "offline", "online", "drop-next"):
        commands.add_parser(command)
    commands.add_parser("turn").add_argument("delta", type=int)
    send = commands.add_parser("deliver")
    send.add_argument("seq", type=int)
    send.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    try:
        with open_dial(args.database) as dial:
            if args.action == "init":
                dial.initialize()
            elif args.action == "state":
                print(json.dumps(dial.observe()))
            elif args.action in ("offline", "online"):
                dial.set_online(args.action == "online")
            elif args.action == "drop-next":
                dial.drop_next_reply()
            elif args.action == "turn":
                print(json.dumps(dial.capture(args.delta)))
            else:
                status, body = deliver(dial.event(args.seq), args.port)
                print(f"HTTP {status}\n{body}")
                return int(status >= 400)
    except (LinkUnavailable, DialConflict) as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
