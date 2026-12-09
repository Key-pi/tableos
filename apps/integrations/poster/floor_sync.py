"""Halls and tables from Poster (table through Poster, step v3.1, PQ-061;
owner 2026-12-09: «столы и залы — из Poster»; plan — docs/architecture/POSTER.md).

``sync_floor`` runs right after the menu (``menu_sync.sync_menu``: after
connecting, by the button, at night, after menu webhooks) when the venue has
tables («Столы и QR-сессии»). Poster is read first, outside any transaction:
the halls (``spots.getSpotTablesHalls``) and the spot's tables
(``spots.getTableHallTables``). Then one transaction under the lock of the
venue's ``PosterConnection``: the venue's halls, then its tables, each by id
and ``no_key`` — the order of the floor plan (``floor_plan.save_hall_layout``,
locks.md); the references are read after the lock, so a second sync finds
the first one's.

What comes over:

- a hall of the spot → ``Hall``: name, order; its size is what its tables
  take (at least 4 × 4). Poster's cells are Botera's cells; a hall bigger than
  Botera's grid is shrunk by a whole factor;
- a table of the spot → ``Table``: hall, place, size, shape (``circle`` →
  round); the name is Poster's title, or Poster's number when it is not
  Botera's (a bar is «Бар» in Poster).

Botera's number is the key of the printed QR code (``Table.deep_link_payload``):
a new link takes Botera's table of the same number that is not linked yet (its
QR codes keep working), a new table gets Poster's number when it is a free
whole number, otherwise the next free one; the number never changes later.
Removed in Poster: the table stops working and leaves the plan; a hall stays
(empty), nothing is deleted. A table back in Poster works again.

Poster owns the names, the plan and the sizes (``selectors.POSTER_FIELDS``,
read only in Admin; the plan of a Poster hall is not arranged in Botera); the
number, the seats and the QR code are Botera's.
"""

from __future__ import annotations

import html
import logging
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from django.db import transaction

from apps.integrations.poster.client import PosterClient, PosterError
from apps.integrations.poster.models import PosterConnection, PosterRef
from apps.partners.models import PartnerBotSettings
from apps.tables.models import HALL_MAX_HEIGHT, HALL_MAX_WIDTH, Hall, Table
from core.i18n import _

logger = logging.getLogger(__name__)

Kind = PosterRef.Kind
FLOOR_TIMEOUT = 30.0
HALL_MIN = 4  # Botera's smallest hall, cells


@dataclass
class FloorReport:
    """What one sync of the floor did, by kind (``PosterRef.Kind``)."""

    created: Counter = field(default_factory=Counter)
    updated: Counter = field(default_factory=Counter)
    removed: Counter = field(default_factory=Counter)
    warnings: list = field(default_factory=list)

    def summary(self) -> str:
        if not any(counter[kind] for counter in (self.created, self.updated, self.removed)
                   for kind in PosterRef.FLOOR_KINDS):
            return ""
        return _(
            "Столы из Poster: новых — {created}, изменено — {updated}, убрано — {removed}.",
            created=self.created[Kind.TABLE], updated=self.updated[Kind.TABLE],
            removed=self.removed[Kind.TABLE],
        )


# --- reading Poster ----------------------------------------------------------------


def _rows(answer) -> list[dict]:
    if not isinstance(answer, list):
        return []
    return [row for row in answer if isinstance(row, dict)]


def fetch_floor(token: str, spot: str) -> tuple[list[dict], list[dict]]:
    """The account's halls and the spot's tables; network only."""

    with PosterClient(token, timeout=FLOOR_TIMEOUT) as client:
        halls = client.call("spots.getSpotTablesHalls")
        tables = client.call("spots.getTableHallTables",
                             params={"spot_id": spot, "without_deleted": 1})
    return _rows(halls), _rows(tables)


def _working(connection: PosterConnection) -> bool:
    return bool(
        connection.status == PosterConnection.Status.ACTIVE
        and connection.spot_id
        and connection.access_token_encrypted
    )


def tables_on(partner_id) -> bool:
    return bool(PartnerBotSettings.objects.filter(
        partner_id=partner_id, module_tables_enabled=True,
    ).exists())


def sync_floor(*, connection_id) -> FloorReport | None:
    """Bring the venue's halls and tables from Poster; ``None`` when there is
    nothing to do (no tables in Botera, Poster not working). Poster's failure
    is a warning of the report: the menu is brought anyway."""

    connection = PosterConnection.objects.filter(pk=connection_id).first()
    if connection is None or not _working(connection) or not tables_on(connection.partner_id):
        return None
    account_number = connection.account_number

    # Network first, outside any transaction.
    try:
        halls, tables = fetch_floor(connection.get_access_token(), str(connection.spot_id))
    except PosterError as exc:
        report = FloorReport()
        report.warnings.append(_("Poster не отдал столы: {reason}", reason=exc.message))
        return report

    with transaction.atomic():
        connection = PosterConnection.objects.select_for_update().get(pk=connection.pk)
        if not _working(connection) or connection.account_number != account_number:
            return None
        report = _FloorWriter(connection).write(halls, tables)
    logger.debug("Poster floor synced for partner %s: %s", connection.partner_id,
                 report.summary())
    return report


# --- Poster's values -----------------------------------------------------------------


def _text(value, model, name: str) -> str:
    """Poster escapes quotes in names (``&#39;``)."""

    return html.unescape(str(value or "")).strip()[: model._meta.get_field(name).max_length]


def _cells(value) -> int:
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return 0
    return max(number, 0)


def _place(row) -> tuple[int, int, int, int]:
    return (_cells(row.get("table_x")), _cells(row.get("table_y")),
            max(_cells(row.get("table_width")), 1), max(_cells(row.get("table_height")), 1))


def _whole(text: str) -> int | None:
    return int(text) if text.isdigit() and 0 < int(text) <= 2_147_483_647 else None


def _load_refs(partner_id) -> dict:
    """The venue's halls and tables of Poster, read under the connection's lock."""

    return {
        (ref.kind, ref.poster_id): ref
        for ref in PosterRef.objects.filter(partner_id=partner_id, kind__in=PosterRef.FLOOR_KINDS)
    }


# --- writing Botera's floor ---------------------------------------------------------------


class _FloorWriter:
    def __init__(self, connection: PosterConnection) -> None:
        self.partner_id = connection.partner_id
        self.spot = str(connection.spot_id)
        self.report = FloorReport()
        partner = {"partner_id": self.partner_id}
        # Halls, then tables, each by id — as the floor plan locks them.
        self.halls = {
            hall.pk: hall for hall in Hall.objects.select_for_update(no_key=True)
            .filter(**partner).order_by("pk")
        }
        self.tables = {
            table.pk: table for table in Table.objects.select_for_update(no_key=True)
            .filter(**partner).order_by("pk")
        }
        self.refs = _load_refs(self.partner_id)
        self.seen: set = set()
        self.linked = {ref.object_id for (kind, _id), ref in self.refs.items()
                       if kind == Kind.TABLE and not ref.removed_in_poster}
        # Tables whose Poster table was removed: a new Poster table of the same
        # number takes the table and its old reference (one reference per row).
        self.left = {ref.object_id: ref for (kind, _id), ref in self.refs.items()
                     if kind == Kind.TABLE and ref.removed_in_poster}
        self.numbers = {table.number for table in self.tables.values()}
        self.hall_of: dict = {}  # Poster hall id → (Botera hall, shrink factor)

    def write(self, halls: list[dict], tables: list[dict]) -> FloorReport:
        mine = [
            row for row in tables
            if str(row.get("spot_id")) == self.spot and str(row.get("is_deleted", "0")) != "1"
            and str(row.get("table_id") or "").strip()
        ]
        by_hall = defaultdict(list)
        for row in mine:
            by_hall[str(row.get("hall_id"))].append(row)
        for row in halls:
            if (str(row.get("spot_id")) == self.spot and str(row.get("delete", "0")) != "1"
                    and str(row.get("hall_id") or "").strip()):
                self._hall(row, by_hall.get(str(row["hall_id"]), []))
        # Whole numbers first: a table named «Бар» takes the next free number
        # after them, not a number Poster gives to another table.
        mine.sort(key=lambda row: (
            _whole(str(row.get("table_num") or "").strip()) is None,
            _whole(str(row.get("table_num") or "").strip()) or 0,
            str(row.get("table_id")),
        ))
        for row in mine:
            self._table(row)
        self._sweep()
        return self.report

    # --- references --------------------------------------------------------------

    def _linked(self, kind, poster_id, objects: dict):
        key = (kind, str(poster_id).strip())
        self.seen.add(key)
        ref = self.refs.get(key)
        return key, ref, (objects.get(ref.object_id) if ref is not None else None)

    def _link(self, key, ref, obj) -> None:
        if ref is None:
            self.refs[key] = PosterRef.objects.create(
                partner_id=self.partner_id, kind=key[0], poster_id=key[1], object_id=obj.pk,
            )
            return
        changed = []
        for name, value in (("poster_id", key[1]), ("object_id", obj.pk),
                            ("removed_in_poster", False)):
            if getattr(ref, name) != value:
                setattr(ref, name, value)
                changed.append(name)
        if changed:
            ref.save(update_fields=[*changed, "updated_at"])

    @staticmethod
    def _assign(obj, values: dict) -> list[str]:
        changed = []
        for name, value in values.items():
            current = getattr(obj, f"{name}_id") if name == "hall" else getattr(obj, name)
            wanted = value.pk if name == "hall" and value is not None else value
            if current != wanted:
                setattr(obj, name, value)
                changed.append(name)
        return changed

    # --- halls -----------------------------------------------------------------

    @staticmethod
    def _shrink(rows: list[dict]) -> int:
        right = max((x + w for x, _y, w, _h in map(_place, rows)), default=0)
        bottom = max((y + h for _x, y, _w, h in map(_place, rows)), default=0)
        return max(1, math.ceil(right / HALL_MAX_WIDTH), math.ceil(bottom / HALL_MAX_HEIGHT))

    @staticmethod
    def _scaled(row, factor: int) -> tuple[int, int, int, int]:
        x, y, w, h = _place(row)
        return (x // factor, y // factor,
                max(1, math.ceil(w / factor)), max(1, math.ceil(h / factor)))

    def _hall(self, row: dict, rows: list[dict]) -> None:
        key, ref, hall = self._linked(Kind.HALL, row["hall_id"], self.halls)
        factor = self._shrink(rows)
        places = [self._scaled(table, factor) for table in rows]
        values = {
            "name": _text(row.get("hall_name"), Hall, "name") or _("Зал"),
            "sort_order": min(_cells(row.get("hall_order")), 32767),
            "width": min(max(HALL_MIN, *(x + w for x, _y, w, _h in places)), HALL_MAX_WIDTH),
            "height": min(max(HALL_MIN, *(y + h for _x, y, _w, h in places)), HALL_MAX_HEIGHT),
        }
        if hall is None:
            hall = Hall.objects.create(partner_id=self.partner_id, **values)
            self.halls[hall.pk] = hall
            self.report.created[Kind.HALL] += 1
        else:
            changed = self._assign(hall, values)
            if changed:
                hall.save(update_fields=[*changed, "updated_at"])
                self.report.updated[Kind.HALL] += 1
        self._link(key, ref, hall)
        self.hall_of[key[1]] = (hall, factor)

    # --- tables ----------------------------------------------------------------

    def _same_number(self, number: int | None) -> Table | None:
        """Botera's table of this number not linked to Poster yet: its QR codes
        are printed, the link keeps them."""

        if number is None:
            return None
        return next((table for table in self.tables.values()
                     if table.number == number and table.pk not in self.linked), None)

    def _new_number(self, number: int | None) -> int:
        if number is not None and number not in self.numbers:
            return number
        return max(self.numbers, default=0) + 1

    def _table(self, row: dict) -> None:
        key, ref, table = self._linked(Kind.TABLE, row["table_id"], self.tables)
        back = ref is not None and ref.removed_in_poster
        poster_number = str(row.get("table_num") or "").strip()
        created = False
        if table is None:
            table = self._same_number(_whole(poster_number))
            back = True
            old = self.left.pop(table.pk, None) if table is not None else None
            if old is not None:
                del self.refs[(Kind.TABLE, old.poster_id)]
                if ref is None:
                    ref = self.refs[key] = old
                else:
                    old.delete()
        if table is None:
            number = self._new_number(_whole(poster_number))
            table = Table(partner_id=self.partner_id, number=number)
            created = True
        hall, factor = self.hall_of.get(str(row.get("hall_id")), (None, 1))
        x, y, w, h = self._scaled(row, factor) if hall is not None else (None, None, 2, 2)
        title = _text(row.get("table_title"), Table, "name")
        values = {
            "name": title or (poster_number[:255] if poster_number != str(table.number) else ""),
            "hall": hall, "plan_x": x, "plan_y": y, "plan_w": w, "plan_h": h,
            "shape": (Table.Shape.ROUND if row.get("table_shape") == "circle"
                      else Table.Shape.SQUARE),
        }
        if back:
            values["is_active"] = True
        if created:
            for name, value in values.items():
                setattr(table, name, value)
            table.save()
            self.tables[table.pk] = table
            self.numbers.add(table.number)
            self.report.created[Kind.TABLE] += 1
        else:
            changed = self._assign(table, values)
            if changed:
                table.save(update_fields=[*changed, "updated_at"])
                self.report.updated[Kind.TABLE] += 1
        self.linked.add(table.pk)
        self._link(key, ref, table)

    # --- what Poster no longer has ---------------------------------------------------

    def _sweep(self) -> None:
        for key, ref in list(self.refs.items()):
            if key in self.seen or ref.removed_in_poster:
                continue
            if key[0] == Kind.TABLE:
                table = self.tables.get(ref.object_id)
                if table is not None:
                    changed = self._assign(table, {"is_active": False, "hall": None,
                                                   "plan_x": None, "plan_y": None})
                    if changed:
                        table.save(update_fields=[*changed, "updated_at"])
            ref.removed_in_poster = True
            ref.save(update_fields=["removed_in_poster", "updated_at"])
            self.report.removed[key[0]] += 1
