from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from secrets import token_hex

from flask import (
    Blueprint, Flask, abort, flash, g, redirect, render_template, request, session, url_for,
)
from werkzeug.routing import IntegerConverter

from database import close_db, get_db, init_db, write_transaction
from ledgers import SHEETS, delivery_sheet, ledger_rows, quote_sheet


workflow = Blueprint("workflow", __name__)
MAX_RECORD_ID = 2**63 - 1

DEPARTMENTS = {
    "sales": "営業",
    "production": "制作",
    "accounting": "経理",
    "shipping": "出荷",
}

STEPS = {
    "due": ("納期確認", "production"),
    "quote": ("見積内容の確定", "sales"),
    "approval": ("見積承認", "accounting"),
    "order": ("受注登録", "sales"),
    "production": ("印刷・加工", "production"),
    "shipping": ("出荷登録", "shipping"),
    "delivery": ("納品確認", "sales"),
}

REQUEST_TYPES = {
    "due": ("confirmation", "仕様・部数を確認し、回答納期を入力してください。"),
    "approval": ("approval", "見積の値引き承認をお願いします。"),
}

PROJECT_FIELDS = ("customer", "product", "specifications", "quantity", "requested_due_date", "note")
STEP_INDEX = {step: index for index, step in enumerate(STEPS)}
PROCESS_STATUS = {
    "waiting": "対応待ち", "in_progress": "進行中",
    "completed": "完了", "superseded": "仕様変更で終了",
}
REQUEST_STATUS = {
    "pending": "未対応", "accepted": "回答済み",
    "returned": "差し戻し", "superseded": "仕様変更で終了",
}

# 工程予定の工程区分(仮。業務ルールが決まったら見直す)
PROCESS_KINDS = ("製版", "印刷", "断裁", "製本", "外注加工")
# 工程表に出す状況は、その案件の「印刷・加工」段階の状態で決める
SCHEDULE_STATUS = {"waiting": "予定", "in_progress": "作業中", "completed": "完了"}

ACTIVE_PROCESS = """
    SELECT * FROM processes
    WHERE project_id = ? AND status IN ('waiting', 'in_progress')
"""


class RecordIdConverter(IntegerConverter):
    # Match SQLite's positive row IDs and bound the length before int conversion.
    regex = r"[0-9]{1,19}"

    def __init__(self, url_map):
        super().__init__(url_map, min=1, max=MAX_RECORD_ID)


def create_app(config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        DATABASE=Path(app.root_path) / "database.db",
        SECRET_KEY=token_hex(32),
        SEED_DEMO_DATA=True,
    )
    if config is not None:
        app.config.update(config)
    app.url_map.converters["record_id"] = RecordIdConverter
    app.teardown_appcontext(close_db)
    app.register_blueprint(workflow)
    with app.app_context():
        init_db(seed_project)
    return app


def current_department():
    return session.get("department", "sales")


def process_owner(step, request_status):
    if step == "due" and request_status == "returned":
        return "sales"
    return STEPS[step][1] if step else None


def flow_indices(step, has_approval):
    step_index = STEP_INDEX.get(step, len(STEPS))
    approval_index = STEP_INDEX["approval"]
    skipped = approval_index if step_index > approval_index and not has_approval else None
    return step_index, skipped


@workflow.app_context_processor
def navigation():
    department = current_department()
    pending_count = get_db().execute(
        "SELECT COUNT(*) FROM requests WHERE recipient = ? AND status = 'pending'",
        (department,),
    ).fetchone()[0]
    return {
        "department": department, "departments": DEPARTMENTS, "steps": STEPS,
        "current_department": DEPARTMENTS[department],
        "flow_steps": [label for label, _ in STEPS.values()],
        "process_status": PROCESS_STATUS,
        "pending_count": pending_count,
        "my_work_count": sum(project["owner"] == department for project in board_projects()),
    }


def require_department(department):
    if current_department() != department:
        abort(403, "この操作は担当部署のみ実行できます。")


def form_text(name, label, *, required=True, max_length=300):
    value = request.form.get(name, "").strip()
    if (required and not value) or len(value) > max_length:
        requirement = f"1〜{max_length}" if required else f"{max_length}以下の"
        abort(400, f"{label}は{requirement}文字で入力してください。")
    return value


def form_date(name, label):
    value = request.form.get(name, "")
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return value
    except ValueError:
        pass
    abort(400, f"{label}は YYYY-MM-DD 形式で入力してください。")


def form_datetime(name, label):
    # <input type="datetime-local"> の値(YYYY-MM-DDTHH:MM)だけを受け付ける
    value = request.form.get(name, "")
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.strftime("%Y-%m-%dT%H:%M") == value:
            return value
    except ValueError:
        pass
    abort(400, f"{label}は日付と時刻で入力してください。")


def form_quantity():
    value = request.form.get("quantity", "")
    if value.isascii() and value.isdigit() and len(value) <= 9 and int(value) > 0:
        return int(value)
    abort(400, "数量は1〜999999999の整数で入力してください。")


def form_name(preferred, legacy):
    return preferred if preferred in request.form else legacy


def project_values():
    return (
        form_text(form_name("customer_name", "customer"), "顧客名"),
        form_text("product", "商品"),
        form_text(form_name("spec", "specifications"), "仕様", max_length=4000),
        form_quantity(),
        form_date(form_name("due_date", "requested_due_date"), "希望納期"),
        form_text("note", "備考", required=False, max_length=1000),
    )


def get_project(db, project_id):
    project = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if project is None:
        abort(404, "案件が見つかりません。")
    return project


def add_request(db, process_id, step, message=None):
    kind, default_message = REQUEST_TYPES[step]
    db.execute(
        """INSERT INTO requests (process_id, sender, recipient, kind, message)
        VALUES (?, ?, ?, ?, ?)""",
        (process_id, "sales", STEPS[step][1], kind, message or default_message),
    )


def open_process(db, project_id, revision, step, message=None):
    process_id = db.execute(
        "INSERT INTO processes (project_id, revision, step) VALUES (?, ?, ?)",
        (project_id, revision, step),
    ).lastrowid
    if step in REQUEST_TYPES:
        add_request(db, process_id, step, message)


def insert_project(db, values):
    project_id = db.execute(
        """INSERT INTO projects (customer, product, specifications, quantity, requested_due_date, note)
        VALUES (?, ?, ?, ?, ?, ?)""",
        values,
    ).lastrowid
    open_process(db, project_id, 1, "due")
    return project_id


def seed_project(db):
    insert_project(db, (
        "サンプル商事（架空）", "展示会チラシ", "A4／両面カラー／コート紙90kg",
        1000, (date.today() + timedelta(days=14)).isoformat(), "",
    ))


def advance(db, process, next_step=None, message=None):
    db.execute(
        """UPDATE processes SET status = 'completed',
        started_at = COALESCE(started_at, CURRENT_TIMESTAMP), finished_at = CURRENT_TIMESTAMP
        WHERE id = ?""",
        (process["id"],),
    )
    if next_step:
        open_process(db, process["project_id"], process["revision"], next_step, message)


def current_due_date(db, project):
    return db.execute(
        """SELECT r.confirmed_due_date FROM requests r JOIN processes p ON p.id = r.process_id
        WHERE p.project_id = ? AND p.revision = ? AND p.step = 'due' AND r.status = 'accepted'""",
        (project["id"], project["revision"]),
    ).fetchone()


def detail_url(project_id):
    return url_for("workflow.detail", project_id=project_id)


def board_projects():
    if "board_projects" not in g:
        rows = get_db().execute(
            """SELECT j.id, j.customer AS customer_name, j.product,
                COALESCE((
                    SELECT a.confirmed_due_date FROM processes d JOIN requests a ON a.process_id = d.id
                    WHERE d.project_id = j.id AND d.revision = j.revision
                      AND d.step = 'due' AND a.status = 'accepted'
                ), j.requested_due_date) AS due_date,
                EXISTS (
                    SELECT 1 FROM processes a JOIN requests ar ON ar.process_id = a.id
                    WHERE a.project_id = j.id AND a.revision = j.revision
                      AND a.step = 'approval' AND ar.status = 'accepted'
                ) AS has_approval,
                p.step, p.status AS process_status, r.status AS request_status
            FROM projects j
            LEFT JOIN processes p ON j.id = p.project_id AND p.status IN ('waiting', 'in_progress')
            LEFT JOIN requests r ON r.id = (SELECT MAX(id) FROM requests WHERE process_id = p.id)
            ORDER BY j.id DESC"""
        )
        g.board_projects = []
        for row in rows:
            step = row["step"]
            owner = process_owner(step, row["request_status"])
            step_index, skipped_step = flow_indices(step, row["has_approval"])
            g.board_projects.append(dict(
                row, owner=owner, department=DEPARTMENTS[owner] if owner else "",
                step_index=step_index, skipped_step=skipped_step,
                status=STEPS[step][0] if step else "納品完了",
                waiting=PROCESS_STATUS[row["process_status"]] if step else "",
            ))
    return g.board_projects


def request_display(item):
    kind, status = item["kind"], item["status"]
    return dict(
        item, type="納期確認" if kind == "confirmation" else "見積承認",
        status_label="承認済み" if kind == "approval" and status == "accepted" else REQUEST_STATUS[status],
        from_department=DEPARTMENTS[item["sender"]], to_department=DEPARTMENTS[item["recipient"]],
    )


def department_requests(department, *, pending_only=False):
    rows = get_db().execute(
        """SELECT r.*, p.project_id, p.revision, j.product, j.customer AS customer_name,
                  j.requested_due_date, j.revision AS current_revision
        FROM requests r
        JOIN processes p ON p.id = r.process_id JOIN projects j ON j.id = p.project_id
        WHERE (r.recipient = ? OR r.sender = ?) AND (NOT ? OR r.status = 'pending')
        ORDER BY (r.status = 'pending') DESC, r.id DESC""",
        (department, None if pending_only else department, pending_only),
    )
    return [request_display(row) for row in rows]


@workflow.get("/")
def index():
    department = current_department()
    projects = board_projects()
    return render_template(
        "index.html",
        pending_requests=department_requests(department, pending_only=True),
        my_projects=[project for project in projects if project["owner"] == department],
        other_projects=[project for project in projects if project["owner"] and project["owner"] != department],
    )


@workflow.get("/work")
def work():
    department = current_department()
    projects = [project for project in board_projects() if project["owner"] == department]
    return render_template("work.html", my_projects=projects)


@workflow.get("/flow")
def flow():
    return render_template("flow.html", projects=board_projects())


def schedule_rows(db):
    """全案件の工程予定(案件の最新版のものだけ)。予定開始の早い順。"""
    rows = db.execute(
        """SELECT s.*, j.customer AS customer_name, j.product, j.order_number,
                  (SELECT p.status FROM processes p
                   WHERE p.project_id = j.id AND p.revision = j.revision AND p.step = 'production'
                   ORDER BY p.id DESC LIMIT 1) AS production_status
        FROM schedules s JOIN projects j ON j.id = s.project_id AND j.revision = s.revision
        ORDER BY s.planned_start, s.id"""
    )
    return [dict(row, schedule_status=SCHEDULE_STATUS.get(row["production_status"], "予定")) for row in rows]


@workflow.get("/schedule")
def schedule():
    # 工程表は案件をまたいで、設備・外注先や担当者の空きを見るための画面(制作の工程予定を表示する)
    db = get_db()
    today = date.today()
    period = [today + timedelta(days=offset) for offset in range(-3, 18)]
    weekdays = "月火水木金土日"
    days = [
        {"label": f"{day.month}/{day.day}", "weekday": weekdays[day.weekday()],
         "holiday": day.weekday() >= 5, "today": day == today}
        for day in period
    ]
    rows = []
    for row in schedule_rows(db):
        start, end = row["planned_start"][:10], row["planned_end"][:10]
        marks = [row["schedule_status"] if start <= day.isoformat() <= end else "" for day in period]
        rows.append(dict(row, marks=marks))
    # 印刷・加工の段階なのに、工程予定がまだ入っていない案件
    unplanned = db.execute(
        """SELECT j.id, j.customer AS customer_name, j.product
        FROM projects j JOIN processes p ON p.project_id = j.id
            AND p.status IN ('waiting', 'in_progress') AND p.step = 'production'
        WHERE NOT EXISTS (SELECT 1 FROM schedules s WHERE s.project_id = j.id AND s.revision = j.revision)
        ORDER BY j.id"""
    ).fetchall()
    return render_template("schedule.html", days=days, rows=rows, unplanned=unplanned)


def work_order_data(db, project):
    """作業指示書の中身と、受注登録済みかどうか。"""
    confirmed_due = current_due_date(db, project)
    order = db.execute(
        """SELECT date(finished_at) AS issued_date FROM processes
        WHERE project_id = ? AND revision = ? AND step = 'order' AND status = 'completed'""",
        (project["id"], project["revision"]),
    ).fetchone()
    data = {
        "project_id": project["id"], "customer_name": project["customer"], "product": project["product"],
        "quantity": project["quantity"], "print_spec": project["specifications"], "note": project["note"],
        "due_date": confirmed_due["confirmed_due_date"] if confirmed_due else "",
        "issued_date": order["issued_date"] if order else "",
        "order_number": project["order_number"] if order else "",
        "delivery_place": project["delivery_address"] if order else "",
    }
    return data, bool(order)


@workflow.get("/ledgers")
def ledgers_page():
    key = request.args.get("sheet", "intake")
    if key not in SHEETS:
        abort(404, "台帳が見つかりません。")
    name, kind, columns = SHEETS[key]
    db = get_db()
    sheet = {"key": key, "name": name, "kind": kind}

    if kind == "list":
        rows = ledger_rows(db, key, board_projects(), schedule_rows(db))
        sheet["headers"] = [label for label, _ in columns]
        sheet["rows"] = [[row[column] if column else None for _, column in columns] for row in rows]
    else:
        # 帳票型は1件ずつ表示する。納品明細は出荷ごと、見積書・作業指示書は案件ごと
        if kind == "delivery":
            targets = [
                {"id": row["id"], "label": f"出荷{row['id']} {row['customer']} {row['product']}"}
                for row in db.execute(
                    "SELECT s.id, j.customer, j.product FROM shipments s JOIN projects j ON j.id = s.project_id ORDER BY s.id DESC"
                )
            ]
        else:
            targets = [
                {"id": project["id"], "label": f"案件{project['id']} {project['customer_name']} {project['product']}"}
                for project in board_projects()
            ]
        target_id = request.args.get("target", type=int)
        if target_id not in [target["id"] for target in targets]:
            target_id = targets[0]["id"] if targets else None
        data = None
        if target_id is not None:
            if kind == "delivery":
                data = delivery_sheet(db, target_id)
            elif kind == "quote":
                data = quote_sheet(db, get_project(db, target_id))
            else:
                data = work_order_data(db, get_project(db, target_id))[0]
        sheet.update(targets=targets, target_id=target_id, data=data)

    sheets = [{"key": key, "name": name} for key, (name, _, _) in SHEETS.items()]
    return render_template("ledgers.html", sheets=sheets, sheet=sheet)


@workflow.post("/department")
def switch_department():
    department = request.form.get("department")
    if department not in DEPARTMENTS:
        department = next((code for code, label in DEPARTMENTS.items() if label == department), None)
    if department not in DEPARTMENTS:
        abort(400, "部署を選択してください。")
    session["department"] = department
    project_id = request.form.get("project_id", type=int)
    page = request.form.get("page")
    if project_id is not None and 0 < project_id <= MAX_RECORD_ID:
        if page == "work_order":
            return redirect(url_for("workflow.work_order", project_id=project_id), code=303)
        return redirect(detail_url(project_id), code=303)
    if page in ("ledgers", "ledgers_page"):
        sheet = request.form.get("sheet")
        return redirect(url_for("workflow.ledgers_page", sheet=sheet if sheet in SHEETS else None), code=303)
    if page in ("work", "requests_page", "requests", "flow", "schedule"):
        return redirect(url_for("workflow.requests_page" if page == "requests" else f"workflow.{page}"), code=303)
    return redirect(url_for("workflow.index"), code=303)


@workflow.post("/projects")
def create_project():
    require_department("sales")
    values = project_values()
    with write_transaction(get_db()) as db:
        project_id = insert_project(db, values)
    flash("案件を登録し、制作へ納期確認を依頼しました。")
    return redirect(detail_url(project_id), code=303)


@workflow.get("/projects/<record_id:project_id>")
def detail(project_id):
    db = get_db()
    # Read the project, current process and requests from the same snapshot.
    db.execute("BEGIN")
    project = get_project(db, project_id)
    history = db.execute(
        "SELECT * FROM processes WHERE project_id = ? ORDER BY id DESC", (project_id,)
    ).fetchall()
    process = next((row for row in history if row["status"] in ("waiting", "in_progress")), None)
    project_requests = db.execute(
        """SELECT r.*, p.revision FROM requests r JOIN processes p ON p.id = r.process_id
        WHERE p.project_id = ? ORDER BY r.id DESC""",
        (project_id,),
    ).fetchall()
    shipment = db.execute("SELECT * FROM shipments WHERE project_id = ?", (project_id,)).fetchone()
    schedules = db.execute(
        "SELECT * FROM schedules WHERE project_id = ? AND revision = ? ORDER BY planned_start, id",
        (project_id, project["revision"]),
    ).fetchall()
    confirmed_due = current_due_date(db, project)
    db.commit()
    current_request = next(
        (row for row in project_requests if process and row["process_id"] == process["id"]), None
    )
    owner = process_owner(
        process["step"] if process else None,
        current_request["status"] if current_request else None,
    )
    step_index, skipped_step = flow_indices(
        process["step"] if process else None,
        any(row["revision"] == project["revision"] and row["kind"] == "approval" and row["status"] == "accepted"
            for row in project_requests),
    )
    return render_template(
        "detail.html", project=project, process=process, history=history,
        project_requests=[request_display(row) for row in project_requests], shipment=shipment,
        confirmed_due=confirmed_due, today=date.today().isoformat(),
        current_request=request_display(current_request) if current_request else None, owner=owner,
        step_index=step_index, skipped_step=skipped_step,
        schedules=schedules, process_kinds=PROCESS_KINDS,
        # 工程予定を入力・削除できるのは、印刷・加工の段階にある案件を制作が開いたときだけ
        can_plan=bool(process and process["step"] == "production" and current_department() == "production"),
    )


@workflow.get("/projects/<record_id:project_id>/work_order")
def work_order(project_id):
    db = get_db()
    project = get_project(db, project_id)
    data, ordered = work_order_data(db, project)
    return render_template("work_order.html", work_order=data, project=project, ordered=ordered)


@workflow.post("/projects/<record_id:project_id>/edit")
def edit_project(project_id):
    require_department("sales")
    values = project_values()
    with write_transaction(get_db()) as db:
        project = get_project(db, project_id)
        process = db.execute(ACTIVE_PROCESS, (project_id,)).fetchone()
        if not process or process["step"] == "delivery":
            abort(409, "出荷登録済みの案件は変更できません。")
        if request.form.get("revision") != str(project["revision"]):
            abort(409, "案件が更新されました。最新の内容を確認してください。")
        if "note" not in request.form:
            values = (*values[:-1], project["note"])
        if values == tuple(project[field] for field in PROJECT_FIELDS):
            return redirect(detail_url(project_id), code=303)

        db.execute(
            "UPDATE requests SET status = 'superseded' WHERE process_id = ? AND status = 'pending'",
            (process["id"],),
        )
        db.execute(
            "UPDATE processes SET status = 'superseded', finished_at = CURRENT_TIMESTAMP WHERE id = ?",
            (process["id"],),
        )
        revision = project["revision"] + 1
        db.execute(
            """UPDATE projects SET customer = ?, product = ?, specifications = ?, quantity = ?,
            requested_due_date = ?, note = ?, revision = ? WHERE id = ?""",
            (*values, revision, project_id),
        )
        open_process(db, project_id, revision, "due")
    flash("案件を更新し、新しい内容で制作へ納期確認を依頼しました。")
    return redirect(detail_url(project_id), code=303)


@workflow.get("/requests")
def requests_page():
    project_requests = department_requests(current_department())
    return render_template("requests.html", project_requests=project_requests)


@workflow.post("/requests/<record_id:request_id>/answer")
def answer_request(request_id):
    with write_transaction(get_db()) as db:
        item = db.execute(
            """SELECT r.*, p.project_id, p.status AS process_status
            FROM requests r JOIN processes p ON p.id = r.process_id WHERE r.id = ?""",
            (request_id,),
        ).fetchone()
        if item is None:
            abort(404, "依頼が見つかりません。")
        require_department(item["recipient"])
        if item["status"] != "pending" or item["process_status"] != "waiting":
            abort(409, "この依頼の受付は終了しました。最新の案件を確認してください。")

        decision = request.form.get("decision")
        if decision is None:
            decision = {"answered": "accepted", "approved": "accepted", "rejected": "returned"}.get(
                request.form.get("result")
            )
        if decision not in ("accepted", "returned"):
            abort(400, "回答区分を選択してください。")
        response = form_text(
            form_name("answer", "response"), "回答", required=decision == "returned", max_length=1000
        )
        confirmed_due = None
        if decision == "accepted" and item["kind"] == "confirmation":
            confirmed_due = form_date("confirmed_due_date", "回答納期")
        db.execute(
            """UPDATE requests SET status = ?, response = ?, confirmed_due_date = ?,
            answered_at = CURRENT_TIMESTAMP WHERE id = ?""",
            (decision, response, confirmed_due, request_id),
        )
        process = db.execute(ACTIVE_PROCESS, (item["project_id"],)).fetchone()
        if item["kind"] == "approval":
            advance(db, process, "order" if decision == "accepted" else "quote")
        elif decision == "accepted":
            advance(db, process, "quote")
    flash("回答を登録しました。")
    return redirect(detail_url(item["project_id"]), code=303)


ACTIONS = {
    "retry_due": ("due", "sales"),
    "quote": ("quote", "sales"),
    "order": ("order", "sales"),
    "start_production": ("production", "production"),
    "finish_production": ("production", "production"),
    "ship": ("shipping", "shipping"),
    "deliver": ("delivery", "sales"),
}


@workflow.post("/projects/<record_id:project_id>/progress")
def update_progress(project_id):
    action = request.form.get("action")
    if action not in ACTIONS:
        abort(400, "操作を選択してください。")
    step, department = ACTIONS[action]
    require_department(department)
    with write_transaction(get_db()) as db:
        project = get_project(db, project_id)
        process = db.execute(ACTIVE_PROCESS, (project_id,)).fetchone()
        if not process or process["step"] != step or request.form.get("process_id") != str(process["id"]):
            abort(409, "工程が更新されました。最新の内容を確認してください。")

        if action == "retry_due":
            last_request = db.execute(
                "SELECT id, status FROM requests WHERE process_id = ? ORDER BY id DESC LIMIT 1",
                (process["id"],),
            ).fetchone()
            if not last_request or last_request["status"] != "returned":
                abort(409, "納期確認を再依頼できるのは差し戻し後です。")
            if request.form.get("request_id") != str(last_request["id"]):
                abort(409, "依頼が更新されました。最新の回答を確認してください。")
            add_request(db, process["id"], "due", form_text("message", "依頼内容", max_length=1000))
        elif action == "quote":
            approval = request.form.get("approval")
            if approval not in ("required", "not_required"):
                abort(400, "値引き承認の要否を選択してください。")
            if approval == "required":
                message = form_text("message", "承認依頼の内容", max_length=1000)
                advance(db, process, "approval", message)
            else:
                advance(db, process, "order")
        elif action == "order":
            db.execute(
                "UPDATE projects SET order_number = ?, delivery_address = ? WHERE id = ?",
                (form_text("order_number", "注文番号"), form_text("delivery_address", "納品先"), project_id),
            )
            advance(db, process, "production")
        elif action == "start_production":
            if process["status"] != "waiting":
                abort(409, "制作はすでに開始されています。")
            db.execute(
                "UPDATE processes SET status = 'in_progress', started_at = CURRENT_TIMESTAMP WHERE id = ?",
                (process["id"],),
            )
        elif action == "finish_production":
            if process["status"] != "in_progress":
                abort(409, "制作の開始を登録してください。")
            advance(db, process, "shipping")
        elif action == "ship":
            quantity = form_quantity()
            if quantity != project["quantity"]:
                abort(400, "出荷数量は案件の数量と一致させてください。")
            db.execute(
                """INSERT INTO shipments (project_id, quantity, shipped_on, carrier, tracking_number)
                VALUES (?, ?, ?, ?, ?)""",
                (project_id, quantity, form_date("shipped_on", "出荷日"),
                 form_text("carrier", "配送業者", required=False),
                 form_text("tracking_number", "追跡番号", required=False)),
            )
            advance(db, process, "delivery")
        elif action == "deliver":
            advance(db, process)

    flash("進捗を更新しました。")
    return redirect(detail_url(project_id), code=303)


@workflow.post("/projects/<record_id:project_id>/schedules")
def add_schedule(project_id):
    # 制作が工程予定(工程区分・設備・外注先・担当者・予定開始/終了日時)を入力する
    require_department("production")
    process_name = request.form.get("process_name")
    if process_name not in PROCESS_KINDS:
        abort(400, "工程区分を選択してください。")
    facility = form_text("facility", "設備・外注先")
    person = form_text("person", "担当者", required=False)
    planned_start = form_datetime("planned_start", "予定開始日時")
    planned_end = form_datetime("planned_end", "予定終了日時")
    if planned_end <= planned_start:
        abort(400, "予定終了日時は予定開始日時より後にしてください。")
    with write_transaction(get_db()) as db:
        project = get_project(db, project_id)
        process = db.execute(ACTIVE_PROCESS, (project_id,)).fetchone()
        if not process or process["step"] != "production":
            abort(409, "工程予定を入力できるのは、印刷・加工の段階の案件です。")
        db.execute(
            """INSERT INTO schedules (project_id, revision, process_name, facility, person, planned_start, planned_end)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (project_id, project["revision"], process_name, facility, person, planned_start, planned_end),
        )
    flash("工程予定を登録しました。")
    return redirect(detail_url(project_id) + "#schedules", code=303)


@workflow.post("/schedules/<record_id:schedule_id>/delete")
def delete_schedule(schedule_id):
    require_department("production")
    with write_transaction(get_db()) as db:
        item = db.execute(
            """SELECT s.project_id, s.revision, j.revision AS current_revision
            FROM schedules s JOIN projects j ON j.id = s.project_id WHERE s.id = ?""",
            (schedule_id,),
        ).fetchone()
        if item is None:
            abort(404, "工程予定が見つかりません。")
        process = db.execute(ACTIVE_PROCESS, (item["project_id"],)).fetchone()
        if item["revision"] != item["current_revision"] or not process or process["step"] != "production":
            abort(409, "この工程予定は変更できません。最新の案件を確認してください。")
        db.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
    flash("工程予定を削除しました。")
    return redirect(detail_url(item["project_id"]) + "#schedules", code=303)
