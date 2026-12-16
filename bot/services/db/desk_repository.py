"""Operations desk. No changes to order statuses or accounting here."""

from contextlib import asynccontextmanager
import json
from .base import BaseRepository
from .client_repository import sealed, opened

ROLES = {"owner": "Владелец", "admin": "Администратор", "operator": "Оператор", "support": "Поддержка"}
FULL = {"admin", "owner"}
ACTIVE = ("pending", "paid", "processing")


def create_desk_tables(c):
    c.execute("""CREATE TABLE IF NOT EXISTS desk_panels (
        bot_id INTEGER NOT NULL, uid INTEGER NOT NULL, mid INTEGER NOT NULL,
        buttons TEXT NOT NULL, origin TEXT NOT NULL, updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(bot_id,uid))""")
    c.execute("""CREATE TABLE IF NOT EXISTS desk_staff (
        uid INTEGER PRIMARY KEY, role TEXT CHECK(role IN ('admin','operator','support')),
        working INTEGER CHECK(working IN (0,1)), changed_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    c.execute("""CREATE TABLE IF NOT EXISTS desk_cases (
        kind TEXT NOT NULL CHECK(kind IN ('o','t')), ref INTEGER NOT NULL,
        assignee INTEGER, dispute INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(kind,ref))""")
    c.execute("""CREATE TABLE IF NOT EXISTS desk_events (
        id INTEGER PRIMARY KEY, actor INTEGER NOT NULL, kind TEXT NOT NULL, ref INTEGER NOT NULL,
        action TEXT NOT NULL, note BLOB, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    c.execute("CREATE INDEX IF NOT EXISTS desk_history ON desk_events(kind,ref,id)")


class DeskRepository(BaseRepository):
    async def rows(self, sql, args=()):
        async with self.lock:
            return await (await self.conn.execute(sql, args)).fetchall()

    @asynccontextmanager
    async def write(self):
        async with self.lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def staff(self, uid, owners):
        rows = await self.rows(
            """SELECT a.user_id, s.role, s.working, s.changed_at
            FROM (SELECT ? AS uid) me LEFT JOIN admins a ON a.user_id=me.uid
            LEFT JOIN desk_staff s ON s.uid=me.uid""",
            (uid,),
        )
        admin, role, working, since = rows[0]
        if uid in owners:
            role = "owner"
        elif not admin:
            return None, False, None
        return role or "admin", working != 0, since if working is not None else None

    async def panel(self, bot_id, uid):
        rows = await self.rows(
            """SELECT mid, buttons, origin,
                 updated_at >= datetime('now','-5 minutes') FROM desk_panels WHERE bot_id=? AND uid=?""",
            (bot_id, uid),
        )
        if not rows:
            return None, {}, "queue:all:0", False
        mid, buttons, origin, recent = rows[0]
        return mid, json.loads(buttons), origin, recent

    async def save_panel(self, bot_id, uid, mid, buttons, origin):
        async with self.write() as c:
            await c.execute(
                """INSERT INTO desk_panels(bot_id,uid,mid,buttons,origin) VALUES(?,?,?,?,?)
                ON CONFLICT(bot_id,uid) DO UPDATE SET mid=excluded.mid, buttons=excluded.buttons,
                origin=excluded.origin,updated_at=CURRENT_TIMESTAMP""",
                (bot_id, uid, mid, json.dumps(buttons), origin),
            )

    async def _record(self, actor, kind, ref, action, note=None):
        data = sealed(["desk", kind, ref, actor], note) if note else None
        await self.conn.execute(
            "INSERT INTO desk_events(actor,kind,ref,action,note) VALUES(?,?,?,?,?)",
            (actor, kind, ref, action, data),
        )

    async def log(self, *args):
        async with self.write():
            await self._record(*args)

    async def history(self, kind=None, ref=None, page=0):
        where, params = ("WHERE kind=? AND ref=?", (kind, ref)) if kind else ("", ())
        rows = await self.rows(
            f"""SELECT actor,kind,ref,action,note,created_at FROM desk_events {where}
                       ORDER BY id DESC LIMIT 6 OFFSET ?""",
            (*params, page * 5),
        )
        return [
            (a, k, r, action, opened(["desk", k, r, a], note) if note else "", ts)
            for a, k, r, action, note, ts in rows
        ]

    async def _handover(self, uid):
        await self.conn.execute(
            """UPDATE desk_cases SET assignee=NULL,version=version+1 WHERE assignee=?""", (uid,)
        )
        await self.conn.execute("UPDATE desk_panels SET buttons='{}' WHERE uid=?", (uid,))

    async def shift(self, uid, working):
        async with self.write() as c:
            await c.execute(
                """INSERT INTO desk_staff(uid,working) VALUES(?,?)
                ON CONFLICT(uid) DO UPDATE SET working=excluded.working,changed_at=CURRENT_TIMESTAMP""",
                (uid, int(working)),
            )
            from .operations_repository import shift_change

            await shift_change(c, uid, working)
            if not working:
                await self._handover(uid)
            await self._record(uid, "staff", uid, "Начало смены" if working else "Конец смены")

    async def change_role(self, actor, uid, expected, role, owners):
        if actor not in owners or uid in owners or role not in {"admin", "operator", "support", "remove"}:
            return False
        async with self.write() as c:
            row = await (
                await c.execute(
                    """SELECT COALESCE(s.role,'admin') FROM admins a
                     LEFT JOIN desk_staff s ON a.user_id=s.uid WHERE a.user_id=?""",
                    (uid,),
                )
            ).fetchone()
            if (row[0] if row else "none") != expected or expected == role:
                return False
            if not row:
                if (
                    role == "remove"
                    or not await (
                        await c.execute("SELECT 1 FROM users WHERE user_id=? AND is_banned=0", (uid,))
                    ).fetchone()
                ):
                    return False
                await c.execute("INSERT INTO admins(user_id,added_by) VALUES(?,?)", (uid, actor))
            await self._handover(uid)
            from .operations_repository import shift_change

            await shift_change(c, uid, False)
            await c.execute("DELETE FROM ops_terms WHERE uid=?", (uid,))
            if role == "remove":
                await c.execute("DELETE FROM admins WHERE user_id=?", (uid,))
                await c.execute("DELETE FROM desk_staff WHERE uid=?", (uid,))
            else:
                await c.execute(
                    """INSERT INTO desk_staff(uid,role) VALUES(?,?) ON CONFLICT(uid)
                                   DO UPDATE SET role=excluded.role""",
                    (uid, role),
                )
            await self._record(actor, "staff", uid, ROLES.get(role, "Доступ отозван"))
            return True

    async def case(self, kind, ref):
        rows = await self.rows(
            "SELECT assignee,dispute,version FROM desk_cases WHERE kind=? AND ref=?", (kind, ref)
        )
        return tuple(rows[0]) if rows else (None, 0, 0)

    async def change(self, actor, kind, ref, version, action, note=None, *, override=False):
        if kind not in ("o", "t"):
            return False
        async with self.write() as c:
            sql = (
                "SELECT status FROM exchange_orders WHERE id=?"
                if kind == "o"
                else "SELECT status FROM tickets WHERE id=?"
            )
            status = await (await c.execute(sql, (ref,))).fetchone()
            if not status or status[0] not in (ACTIVE if kind == "o" else ("open",)):
                return False
            await c.execute("INSERT OR IGNORE INTO desk_cases(kind,ref) VALUES(?,?)", (kind, ref))
            assigned, hold, rev = await (
                await c.execute(
                    "SELECT assignee,dispute,version FROM desk_cases WHERE kind=? AND ref=?", (kind, ref)
                )
            ).fetchone()
            if rev != version or (assigned not in (None, actor) and not override):
                return False
            if action == "take" and assigned is None:
                assigned, label = actor, "Взято в работу"
            elif action == "release" and assigned:
                assigned, label = None, "Возвращено в очередь"
            elif action == "hold" and not hold and note and kind == "o" and status[0] == "paid":
                hold, label = 1, "Открыт спор"
                await c.execute("UPDATE ops_receipts SET active=0 WHERE order_id=?", (ref,))
            elif action == "resolve" and hold and note:
                hold, label = 0, "Спор снят"
            elif action == "note" and note:
                label = "Заметка"
            else:
                return False
            await c.execute(
                "UPDATE desk_cases SET assignee=?,dispute=?,version=version+1 WHERE kind=? AND ref=?",
                (assigned, hold, kind, ref),
            )
            await self._record(actor, kind, ref, label, note)
            return True

    async def work(self, scope, uid, page=0, *, support=False):
        filters = {
            "all": "1",
            "mine": "assignee=?",
            "checks": "kind='o' AND status IN ('paid','processing') AND dispute=0",
            "pending": "status='pending'",
            "tickets": "kind='t'",
            "dispute": "dispute=1",
            "free": "assignee IS NULL",
            "details": "phase='details'",
            "waiting": "kind='t' AND unanswered=1",
        }
        condition = filters[scope]
        params = (uid,) if scope == "mine" else ()
        if support:
            condition += " AND kind='t'"
        return await self.rows(
            f"""
          WITH jobs AS (
            SELECT 'o' AS kind,o.id ref,COALESCE(o.public_order_number,o.id) num,o.status,
             o.crypto_type asset,o.amount_rub amount,COALESCE(q.queued_at,o.paid_at,o.created_at) ts,
             q.phase phase,q.started started,0 unanswered FROM exchange_orders o
             LEFT JOIN admin_order_queue q ON q.order_id=o.id AND q.closed=0 AND
               q.phase=CASE WHEN o.status='pending' THEN 'details' ELSE 'review' END
             WHERE o.status IN ('pending','paid','processing')
            UNION ALL
            SELECT 't',t.id,t.id,t.status,'',0,t.updated_at,NULL,0,
              COALESCE((SELECT 1-m.is_admin FROM ticket_messages m WHERE m.ticket_id=t.id ORDER BY m.id DESC LIMIT 1),1)
              FROM tickets t WHERE t.status='open'
          ), entries AS (
            SELECT j.*,c.assignee,COALESCE(c.dispute,0) dispute FROM jobs j
             LEFT JOIN desk_cases c ON c.kind=j.kind AND c.ref=j.ref
          )
          SELECT kind,ref,num,status,asset,amount,ts,phase,assignee,dispute,unanswered FROM entries WHERE {condition}
          ORDER BY CASE WHEN started=1 AND dispute=0 THEN 0 WHEN dispute=1 THEN 1 WHEN status='processing' THEN 2
             WHEN phase IS NOT NULL OR status='paid' OR unanswered=1 THEN 3 ELSE 4 END, ts,kind,ref LIMIT 7 OFFSET ?
        """,
            (*params, page * 6),
        )

    async def find(self, query, support=False):
        term = query.strip().lstrip("@#№").strip()
        n = int(term) if term.isdecimal() and len(term) <= 18 else -1
        hits = []
        if n > 0 and not support:
            hits += await self.rows(
                """SELECT 'o',id,COALESCE(public_order_number,id),status FROM exchange_orders
               WHERE public_order_number=? OR id=? ORDER BY public_order_number=? DESC LIMIT 2""",
                (n, n, n),
            )
        if n > 0:
            hits += await self.rows("SELECT 't',id,id,status FROM tickets WHERE id=?", (n,))
        hits += await self.rows(
            """SELECT 'u',user_id,user_id,COALESCE(username,'') FROM users
                WHERE user_id=? OR username=? COLLATE NOCASE OR referral_code=? COLLATE NOCASE LIMIT 6""",
            (n, term, term),
        )
        return hits

    async def set_option(self, uid, key, old, new, default, description):
        async with self.write() as c:
            row = await (await c.execute("SELECT value FROM system_settings WHERE key=?", (key,))).fetchone()
            if (row[0] if row else default) != old:
                return False
            await c.execute(
                """INSERT INTO system_settings(key,value,updated_by,updated_at)
                VALUES(?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                updated_by=excluded.updated_by,updated_at=CURRENT_TIMESTAMP""",
                (key, new, uid),
            )
            await self._record(uid, "settings", 0, description)
            return True
