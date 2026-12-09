from datetime import date, timedelta
from pathlib import Path
from secrets import token_hex

from flask import (
    Blueprint, Flask, abort, flash, redirect, render_template, request, session, url_for,
)
from werkzeug.routing import IntegerConverter

from database import close_db, get_db, init_db, write_transaction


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

PROJECT_FIELDS = (
    ("customer", "顧客名", "text"),
    ("product", "商品", "text"),
    ("specifications", "仕様", "textarea"),
    ("quantity", "数量", "number"),
    ("requested_due_date", "希望納期", "date"),
)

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


@workflow.app_context_processor
def navigation():
    department = current_department()
    pending_count = get_db().execute(
        "SELECT COUNT(*) FROM requests WHERE recipient = ? AND status = 'pending'",
        (department,),
    ).fetchone()[0]
    return {
        "department": department, "departments": DEPARTMENTS, "steps": STEPS,
        "pending_count": pending_count, "project_fields": PROJECT_FIELDS,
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


def form_quantity():
    value = request.form.get("quantity", "")
    if value.isascii() and value.isdigit() and len(value) <= 9 and int(value) > 0:
        return int(value)
    abort(400, "数量は1〜999999999の整数で入力してください。")


def project_values():
    return (
        form_text("customer", "顧客名"),
        form_text("product", "商品"),
        form_text("specifications", "仕様", max_length=4000),
        form_quantity(),
        form_date("requested_due_date", "希望納期"),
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
        """INSERT INTO projects (customer, product, specifications, quantity, requested_due_date)
        VALUES (?, ?, ?, ?, ?)""",
        values,
    ).lastrowid
    open_process(db, project_id, 1, "due")
    return project_id


def seed_project(db):
    insert_project(db, (
        "サンプル商事（架空）", "展示会チラシ", "A4／両面カラー／コート紙90kg",
        1000, (date.today() + timedelta(days=14)).isoformat(),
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


@workflow.get("/")
def index():
    rows = get_db().execute(
        """SELECT j.*, p.step, p.status AS process_status, r.status AS request_status
        FROM projects j
        LEFT JOIN processes p ON j.id = p.project_id AND p.status IN ('waiting', 'in_progress')
        LEFT JOIN requests r ON r.id = (SELECT MAX(id) FROM requests WHERE process_id = p.id)
        ORDER BY j.id DESC"""
    ).fetchall()
    projects = [
        dict(row, owner=process_owner(row["step"], row["request_status"])) for row in rows
    ]
    return render_template("index.html", projects=projects)


@workflow.post("/department")
def switch_department():
    department = request.form.get("department")
    if department not in DEPARTMENTS:
        abort(400, "部署を選択してください。")
    session["department"] = department
    project_id = request.form.get("project_id", type=int)
    if project_id is not None and 0 < project_id <= MAX_RECORD_ID:
        return redirect(detail_url(project_id), code=303)
    if request.form.get("page") == "requests":
        return redirect(url_for("workflow.requests_page"), code=303)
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
    confirmed_due = current_due_date(db, project)
    db.commit()
    current_request = next(
        (row for row in project_requests if process and row["process_id"] == process["id"]), None
    )
    owner = process_owner(
        process["step"] if process else None,
        current_request["status"] if current_request else None,
    )
    return render_template(
        "detail.html", project=project, process=process, history=history,
        project_requests=project_requests, shipment=shipment,
        confirmed_due=confirmed_due, today=date.today().isoformat(),
        current_request=current_request, owner=owner,
    )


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
        if values == tuple(project[field] for field, _, _ in PROJECT_FIELDS):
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
            requested_due_date = ?, revision = ? WHERE id = ?""",
            (*values, revision, project_id),
        )
        open_process(db, project_id, revision, "due")
    flash("案件を更新し、新しい内容で制作へ納期確認を依頼しました。")
    return redirect(detail_url(project_id), code=303)


@workflow.get("/requests")
def requests_page():
    department = current_department()
    project_requests = get_db().execute(
        """SELECT r.*, p.project_id, p.revision, j.product, j.revision AS current_revision
        FROM requests r
        JOIN processes p ON p.id = r.process_id JOIN projects j ON j.id = p.project_id
        WHERE r.recipient = ? OR r.sender = ?
        ORDER BY (r.status = 'pending') DESC, r.id DESC""",
        (department, department),
    ).fetchall()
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
        if decision not in ("accepted", "returned"):
            abort(400, "回答区分を選択してください。")
        response = form_text("response", "回答", required=decision == "returned", max_length=1000)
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
