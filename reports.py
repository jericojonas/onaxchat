import hashlib
import json
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from statistics import mean

from storage import now


class ReportLimitExceeded(ValueError):
    pass


def observed_status(db, user, date_from, date_to, zone, generated_at, brand, owner):
    start, end = date_from.timestamp(), min(date_to.timestamp(), datetime.fromisoformat(generated_at).timestamp())
    visible = {row[0] for row in db.execute(
        "SELECT id FROM chat_groups" if user["role"] == "admin" else
        "SELECT brand FROM agent_groups WHERE agent_id=?", () if user["role"] == "admin" else (user["id"],))}
    if brand:
        visible.intersection_update({brand})
    selected_owner = user["id"] if owner == "mine" else owner
    people = {row["id"]: dict(row) for row in db.execute("SELECT id,name FROM agents")
              if not selected_owner or row["id"] == selected_owner}
    memberships = defaultdict(set)
    for row in db.execute("SELECT agent_id,brand FROM agent_groups"):
        memberships[row["agent_id"]].add(row["brand"])
    eligible = {key for key in people if memberships[key] & visible or user["role"] == "admin" and not brand}
    eligible.update(row[0] for row in db.execute(
        "SELECT DISTINCT h.agent_id FROM agent_status_history h,json_each(h.group_ids) g "
        "WHERE g.value IN (SELECT value FROM json_each(?)) AND julianday(h.occurred_at)<julianday(?) "
        "AND julianday(h.observed_until)>=julianday(?)",
        (json.dumps(sorted(visible)), date_to.isoformat(), date_from.isoformat())))
    people = {key: value for key, value in people.items() if key in eligible}
    history = db.execute(
        "SELECT * FROM agent_status_history WHERE julianday(occurred_at)<julianday(?) "
        "AND julianday(observed_until)>=julianday(?) AND agent_id IN (SELECT value FROM json_each(?)) "
        "ORDER BY agent_id,julianday(occurred_at),id LIMIT 10001",
        (date_to.isoformat(), date_from.isoformat(), json.dumps(sorted(people))))
    observations = defaultdict(list)
    count = 0
    for row in history:
        count += 1
        if count > 10000:
            raise ReportLimitExceeded("Histori aktivitas melebihi 10.000 interval. Persempit periode/filter.")
        observations[row["agent_id"]].append(row)
    timelines, points = {}, {start, max(start, end)}
    for agent_id in people:
        segments, cursor = [], start
        for row in observations[agent_id]:
            left = max(start, datetime.fromisoformat(row["occurred_at"]).timestamp())
            right = min(end, datetime.fromisoformat(row["observed_until"]).timestamp())
            if right <= left:
                continue
            if left > cursor:
                segments.append((cursor, left, "unknown", False))
            state = "logged_out" if not row["online"] else "accepting" if row["accepting"] else "not_accepting"
            if not (set(json.loads(row["group_ids"])) & visible or user["role"] == "admin" and not brand):
                state = "excluded"
            ready = bool(set(json.loads(row["ready_groups"])) & visible)
            segments.append((left, right, state, ready))
            cursor = right
        if cursor < end:
            segments.append((cursor, end, "unknown", False))
        timelines[agent_id] = segments
        for left, right, _, _ in segments:
            points.update((left, right))
    # Sweep interval boundaries: availability is a union, never a sum of agent hours.
    changes = defaultdict(list)
    for segments in timelines.values():
        for left, right, state, ready in segments:
            changes[left].append((1, state, ready))
            changes[right].append((-1, state, ready))
    available, known, union = 0, 0, []
    boundaries = sorted(points)
    for index, left in enumerate(boundaries[:-1]):
        for direction, state, ready in changes[left]:
            available += direction * ready
            known += direction * (state != "unknown")
        right = boundaries[index + 1]
        state = "online" if available else "offline" if people and known == len(people) else "unknown"
        union.append((left, right, state))

    def overlap(left, right, period_start, period_end):
        return max(0, min(right, period_end) - max(left, period_start))

    def iso(value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat()

    daily, days = [], []
    day, last = date_from.astimezone(zone).date(), (date_to - timedelta(microseconds=1)).astimezone(zone).date()
    if len(people) * ((last - day).days + 1) > 100000:
        raise ReportLimitExceeded("Timeline melebihi 100.000 baris agen/hari. Persempit periode/filter.")
    while day <= last:
        left = max(start, datetime.combine(day, time.min, zone).timestamp())
        full_right = min(date_to.timestamp(), datetime.combine(day + timedelta(days=1), time.min, zone).timestamp())
        right = min(full_right, end)
        values = {key: sum(overlap(a, b, left, right) for a, b, state in union if state == key)
                  for key in ("online", "offline", "unknown")}
        observed = values["online"] + values["offline"]
        daily.append({"date": day.isoformat(), "available_seconds": values["online"] if observed else None,
                      "known_seconds": observed, "unknown_seconds": values["unknown"]})
        agent_rows = []
        for agent_id, person in people.items():
            row = {**person, "segments": [], **{f"{key}_seconds": 0 for key in
                   ("accepting", "not_accepting", "logged_out", "unknown")}}
            for a, b, state, _ in timelines[agent_id]:
                if state == "excluded":
                    state = "unknown"
                duration = overlap(a, b, left, right)
                if duration:
                    row["segments"].append({"start": iso(max(a, left)), "end": iso(min(b, right)), "state": state})
                    row[f"{state}_seconds"] += duration
            agent_rows.append(row)
        days.append({"date": day.isoformat(), "start": iso(left), "end": iso(full_right),
                     "measured_to": iso(max(left, right)), "agents": sorted(agent_rows, key=lambda row: row["name"].casefold())})
        day += timedelta(days=1)
    known_seconds = sum(row["known_seconds"] for row in daily)
    return {
        "seconds": sum(row["available_seconds"] or 0 for row in daily) if known_seconds else None,
        "known_seconds": known_seconds, "unknown_seconds": sum(row["unknown_seconds"] for row in daily), "daily": daily,
    }, {"days": days}


def build_report(db, *, user, chat_scope, date_from, date_to, zone, brand="", owner="", raw_forms=False):
    # Ownership stays on chats until finish_thread saves the closed visit snapshot.
    assignee = "(CASE WHEN t.id=c.current_thread_id AND t.closed_at IS NULL THEN c.agent_id ELSE t.agent_id END)"
    clauses = [chat_scope, "julianday(t.created_at)>=julianday(?)",
               "julianday(t.created_at)<julianday(?)"]
    params = [user["role"], user["id"], date_from.isoformat(), date_to.isoformat()]
    for clause, value in (("c.brand=?", brand), (f"{assignee}=?", user["id"] if owner == "mine" else owner)):
        if value:
            clauses.append(clause)
            params.append(value)
    where = " AND ".join(clauses)
    rows = db.execute(
        "SELECT t.id AS thread_id,t.chat_id,c.customer_id,c.brand,g.name AS group_name,t.customer_name,c.status AS current_status,"
        f"{assignee} AS agent_id,a.name AS agent_name,t.created_at,t.closed_at,t.legacy,"
        "CASE WHEN rc.group_id=c.brand THEN rc.available END AS available_at_start "
        "FROM threads t JOIN chats c ON c.id=t.chat_id "
        "LEFT JOIN thread_report_context rc ON rc.thread_id=t.id "
        f"JOIN chat_groups g ON g.id=c.brand LEFT JOIN agents a ON a.id={assignee} "
        "WHERE " + where + " ORDER BY julianday(t.created_at),t.id LIMIT 10001", params,
    ).fetchall()
    if len(rows) > 10000:
        raise ReportLimitExceeded("Laporan melebihi 10.000 kunjungan. Persempit periode atau filter.")
    records = {row["thread_id"]: {**dict(row), "customer_messages": 0, "agent_messages": 0,
                                "first_response_seconds": None, "duration_seconds": None} for row in rows}
    agents = {}

    def agent_stats(agent_id, name):
        if agent_id not in agents:
            agents[agent_id] = {"id": agent_id, "name": name, "assigned_chats": 0, "public_replies": 0,
                                "first_responses": [], "durations": []}
        return agents[agent_id]

    first_messages = {}
    events = db.execute(
        "SELECT e.thread_id,e.sender_role,e.author_id,a.name AS agent_name,e.created_at "
        "FROM events e JOIN threads t ON t.id=e.thread_id JOIN chats c ON c.id=t.chat_id "
        "LEFT JOIN agents a ON a.id=e.author_id WHERE " + where +
        " AND e.private=0 AND e.kind IN ('message','file') "
        "AND e.sender_role IN ('customer','agent','bot') "
        "ORDER BY e.thread_id,julianday(e.created_at),e.rowid", params,
    )
    for item in events:
        record = records[item["thread_id"]]
        timestamp = datetime.fromisoformat(item["created_at"])
        if item["sender_role"] == "customer":
            record["customer_messages"] += 1
            first_messages.setdefault(item["thread_id"], timestamp)
        else:
            record["agent_messages"] += 1
            contributor = agent_stats(item["author_id"], item["agent_name"]) if item["author_id"] else None
            if contributor:
                contributor["public_replies"] += 1
            first = first_messages.get(item["thread_id"])
            if not record["legacy"] and first is not None and record["first_response_seconds"] is None:
                seconds = (timestamp - first).total_seconds()
                record["first_response_seconds"] = seconds
                if contributor:
                    contributor["first_responses"].append(seconds)

    daily = {}
    day = date_from.astimezone(zone).date()
    last = (date_to - timedelta(microseconds=1)).astimezone(zone).date()
    for offset in range((last - day).days + 1):
        daily[(day + timedelta(days=offset)).isoformat()] = []
    hourly = [0] * 24
    groups = defaultdict(list)
    for record in records.values():
        started = datetime.fromisoformat(record["created_at"])
        if record["closed_at"] and not record["legacy"]:
            duration = (datetime.fromisoformat(record["closed_at"]) - started).total_seconds()
            if duration >= 0:
                record["duration_seconds"] = duration
        local = started.astimezone(zone)
        daily[local.date().isoformat()].append(record)
        hourly[local.hour] += 1
        groups[record["brand"]].append(record)
        if record["agent_id"]:
            assigned = agent_stats(record["agent_id"], record["agent_name"])
            assigned["assigned_chats"] += 1
            if record["duration_seconds"] is not None:
                assigned["durations"].append(record["duration_seconds"])

    def stats(items):
        responses = [item["first_response_seconds"] for item in items if item["first_response_seconds"] is not None]
        durations = [item["duration_seconds"] for item in items if item["duration_seconds"] is not None]
        return {
            "total_chats": len(items), "closed_chats": sum(bool(item["closed_at"]) for item in items),
            "assigned_chats": sum(bool(item["agent_id"]) for item in items),
            "customers": len({item["customer_id"] for item in items}),
            "customer_messages": sum(item["customer_messages"] for item in items),
            "agent_messages": sum(item["agent_messages"] for item in items),
            "first_response_seconds": mean(responses) if responses else None, "response_samples": len(responses),
            "duration_seconds": mean(durations) if durations else None, "duration_samples": len(durations),
        }

    agent_rows = []
    for value in agents.values():
        responses, durations = value.pop("first_responses"), value.pop("durations")
        agent_rows.append({**value, "first_response_seconds": mean(responses) if responses else None,
                           "response_samples": len(responses),
                           "duration_seconds": mean(durations) if durations else None,
                           "duration_samples": len(durations)})
    tag_counts = defaultdict(int)
    for record in records.values():
        record["tags"] = []
    for row in db.execute(
        "SELECT tt.thread_id,tt.tag FROM thread_tags tt JOIN threads t ON t.id=tt.thread_id "
        "JOIN chats c ON c.id=t.chat_id WHERE " + where + " ORDER BY tt.tag", params):
        records[row["thread_id"]]["tags"].append(row["tag"])
        tag_counts[row["tag"]] += 1
    tags = sorted(({"tag": tag, "visits": count} for tag, count in tag_counts.items()),
                  key=lambda row: (-row["visits"], row["tag"]))
    tagged = sum(bool(record["tags"]) for record in records.values())
    forms, form_rows, submitted = {}, [], set()
    form_events = db.execute(
        "SELECT e.thread_id,e.content,e.created_at,rc.widget_id,rc.group_id,rc.form_definition,fg.name AS form_group_name "
        "FROM events e JOIN threads t ON t.id=e.thread_id JOIN chats c ON c.id=t.chat_id "
        "LEFT JOIN thread_report_context rc ON rc.thread_id=t.id LEFT JOIN chat_groups fg ON fg.id=rc.group_id WHERE " + where +
        " AND e.kind='filled_form' AND e.private=0 ORDER BY julianday(e.created_at),e.rowid LIMIT 10001", params)
    for index, item in enumerate(form_events):
        if index == 10000:
            raise ReportLimitExceeded("Laporan melebihi 10.000 pengisian form. Persempit periode/filter.")
        if item["thread_id"] in submitted:
            continue
        submitted.add(item["thread_id"])
        answers = json.loads(item["content"])
        definition = json.loads(item["form_definition"]) if item["form_definition"] else [
            {"id": field["id"], "label": field["label"], "type": "select" if field["id"] == "category" else "unknown",
             "required": None, "options": []} for field in answers]
        record = records[item["thread_id"]]
        group_id = item["group_id"] or record["brand"]
        form_id = hashlib.sha256(json.dumps([item["widget_id"], group_id, definition],
                                           sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:20]
        form = forms.setdefault(form_id, {
            "id": form_id, "widget_id": item["widget_id"], "group_id": group_id,
            "group_name": item["form_group_name"] or record["group_name"], "legacy_schema": not bool(item["form_definition"]),
            "first_recorded": item["created_at"], "filled": 0,
            "questions": [{**field, "answers": 0, "choices": {option: 0 for option in
                           (["Ya", "Tidak"] if field["type"] == "checkbox" else field["options"])}} for field in definition],
        })
        form["filled"] += 1
        by_id = {field["id"]: field["answer"] for field in answers}
        for question in form["questions"]:
            answer = by_id.get(question["id"], "")
            if answer != "":
                question["answers"] += 1
                if question["type"] in {"select", "checkbox"}:
                    question["choices"][answer] = question["choices"].get(answer, 0) + 1
            if raw_forms:
                if len(form_rows) == 100000:
                    raise ReportLimitExceeded("Ekspor melebihi 100.000 baris. Persempit periode/filter.")
                form_rows.append({"form_id": form_id, "thread_id": item["thread_id"], "chat_id": record["chat_id"],
                                  "group_name": form["group_name"], "created_at": item["created_at"],
                                  "question": question["label"], "answer": answer})
    for form in forms.values():
        for question in form["questions"]:
            question["choices"] = [{"answer": answer, "count": count,
                                    "percentage": count / question["answers"] * 100 if question["answers"] else 0}
                                   for answer, count in question["choices"].items()]
    missed, tag_daily, chat_daily = [], [], []
    missed_hours = [{"hour": hour, "missed_chats": 0} for hour in range(24)]
    chat_hours = [{"hour": hour, "online": 0, "offline": 0, "unknown": 0} for hour in range(24)]
    for key, items in daily.items():
        heat = [0] * 24
        tag_row = {"date": key, "tagged": 0, "untagged": 0, "tags": {}}
        chat_row = {"date": key, "online": 0, "offline": 0, "unknown": 0}
        for record in items:
            hour = datetime.fromisoformat(record["created_at"]).astimezone(zone).hour
            record["missed"] = (bool(record["closed_at"]) and not record["legacy"] and
                                bool(record["customer_messages"] or record["thread_id"] in submitted) and
                                record["agent_messages"] == 0)
            heat[hour] += record["missed"]
            missed_hours[hour]["missed_chats"] += record["missed"]
            tag_row["tagged" if record["tags"] else "untagged"] += 1
            for tag in record["tags"]:
                tag_row["tags"][tag] = tag_row["tags"].get(tag, 0) + 1
            status = "unknown" if record["available_at_start"] is None else "online" if record["available_at_start"] else "offline"
            chat_row[status] += 1
            chat_hours[hour][status] += 1
        missed.append({"date": key, "missed_chats": sum(heat), "hours": heat})
        tag_daily.append(tag_row)
        chat_daily.append(chat_row)
    routing = db.execute(
        "SELECT rh.thread_id,rh.agent_id,rh.status,rh.occurred_at,a.name FROM routing_history rh "
        "JOIN threads t ON t.id=rh.thread_id JOIN chats c ON c.id=t.chat_id "
        "LEFT JOIN agents a ON a.id=rh.agent_id WHERE " + where +
        " ORDER BY rh.thread_id,julianday(rh.occurred_at),rh.id", params).fetchall()
    waiting, waits, abandoned, activity, previous = {}, [], 0, {}, {}
    for row in routing:
        thread_id = row["thread_id"]
        timestamp = datetime.fromisoformat(row["occurred_at"])
        if row["status"] == "queued":
            waiting.setdefault(thread_id, timestamp)
        elif thread_id in waiting:
            elapsed = max(0, (timestamp - waiting.pop(thread_id)).total_seconds())
            if row["status"] == "active":
                waits.append(elapsed)
            elif row["status"] == "closed":
                abandoned += 1
        if row["agent_id"]:
            value = activity.setdefault(row["agent_id"], {
                "id": row["agent_id"], "name": row["name"], "assignments": 0, "inactive": 0})
            prior = previous.get(thread_id)
            if row["status"] == "active" and (not prior or prior["agent_id"] != row["agent_id"] or prior["status"] == "queued"):
                value["assignments"] += 1
            if row["status"] == "inactive":
                value["inactive"] += 1
        previous[thread_id] = row
    status_history = [dict(row) for row in db.execute(
        "SELECT h.agent_id,a.name,h.online,h.accepting,h.occurred_at FROM agent_status_history h "
        "JOIN agents a ON a.id=h.agent_id WHERE julianday(h.occurred_at)>=julianday(?) "
        "AND julianday(h.occurred_at)<julianday(?) "
        "AND ((?='admin' AND ?='') OR EXISTS (SELECT 1 FROM agent_groups ag WHERE ag.agent_id=h.agent_id "
        "AND (?='' OR ag.brand=?) AND (?='admin' OR EXISTS "
        "(SELECT 1 FROM agent_groups mine WHERE mine.agent_id=? AND mine.brand=ag.brand)))) "
        "AND (?='' OR h.agent_id=?) ORDER BY julianday(h.occurred_at),h.id LIMIT 10001",
        (date_from.isoformat(), date_to.isoformat(), user["role"], brand, brand, brand, user["role"], user["id"],
         user["id"] if owner == "mine" else owner, user["id"] if owner == "mine" else owner))]
    if len(status_history) > 10000:
        raise ReportLimitExceeded("Histori aktivitas melebihi 10.000 perubahan. Persempit periode/filter.")
    generated_at = now()
    availability, status_activity = observed_status(db, user, date_from, date_to, zone, generated_at, brand, owner)
    availability.update({"chats": {key: sum(row[key] for row in chat_daily) for key in ("online", "offline", "unknown")},
                         "chat_daily": chat_daily, "chat_hourly": chat_hours})
    return {
        "generated_at": generated_at, "timezone": zone.key, "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(), "summary": stats(list(records.values())),
        "daily": [{"date": key, **stats(value)} for key, value in daily.items()],
        "hourly": [{"hour": hour, "total_chats": value} for hour, value in enumerate(hourly)],
        "groups": [{"id": key, "name": value[0]["group_name"], **stats(value)} for key, value in sorted(groups.items())],
        "agents": sorted(agent_rows, key=lambda value: ((value["name"] or "").casefold(), value["id"])),
        "tags": tags,
        "tag_usage": {"tagged": tagged, "untagged": len(records) - tagged, "daily": tag_daily,
                      "rows": [{**row, "percentage": row["visits"] / tagged * 100} for row in tags]},
        "missed": {"total": sum(row["missed_chats"] for row in missed), "daily": missed, "hourly": missed_hours,
                   "unknown_legacy": sum(bool(record["legacy"]) for record in records.values())},
        "availability": availability, "status_activity": status_activity,
        "forms": list(forms.values()), "form_rows": form_rows,
        "queue": {"completed": len(waits), "abandoned": abandoned,
                  "wait_seconds": mean(waits) if waits else None,
                  "data_since": min((row["occurred_at"] for row in routing), default=None)},
        "activity": sorted(activity.values(), key=lambda value: ((value["name"] or "").casefold(), value["id"])),
        "status_history": status_history,
        "rows": [{key: value for key, value in record.items() if key != "legacy"} for record in records.values()],
    }
