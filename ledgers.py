# 台帳(Excel表示)の中身を作る。シートの並びと列の順番は、現行のExcel(各エクセルテンプレート)に合わせる。
# kind: "list" は一覧型(1行目が見出し)。それ以外は帳票型で、マスの配置は templates/ledgers.html で決める。
# 列の第2要素が None の列は、まだDBに持っていない項目なので空欄になる。
SHEETS = {
    "intake": ("受付台帳", "list", (
        ("受付番号", "project_id"), ("受付日", "received_on"), ("顧客名", "customer"),
        ("営業担当", None), ("商品名", "product"), ("部数", "quantity"), ("用紙", None),
        ("希望納期", "requested_due_date"), ("回答納期", "confirmed_due_date"),
        ("状況", "project_status"), ("備考", "note"),
    )),
    "orders": ("受注台帳", "list", (
        ("受注番号", "order_number"), ("受付番号", "project_id"), ("見積番号", None),
        ("受注日", "ordered_on"), ("顧客名", "customer"), ("営業担当", None),
        ("商品名", "product"), ("部数", "quantity"), ("用紙", None), ("仕様", "specifications"),
        ("確定納期", "confirmed_due_date"), ("入稿データ名", None), ("納品先", "delivery_address"),
        ("備考", "note"),
    )),
    "quotes": ("見積書", "quote", ()),
    "work_orders": ("作業指示書", "work_order", ()),
    "processes": ("工程表", "list", (
        ("受注番号", "order_number"), ("案件名", "product"), ("工程区分", "process_name"),
        ("設備・外注先", "facility"), ("担当者", "person"), ("予定開始日時", "planned_start"),
        ("予定終了日時", "planned_end"), ("実績終了日時", None), ("状況", "schedule_status"), ("備考", None),
    )),
    "shipments": ("出荷台帳", "list", (
        ("出荷番号", "shipment_id"), ("受注番号", "order_number"), ("出荷日", "shipped_on"),
        ("顧客名", "customer"), ("納品先", "delivery_address"), ("商品名", "product"),
        ("分納回", None), ("実出荷数", "shipped_quantity"), ("配送業者", "carrier"),
        ("追跡番号", "tracking_number"), ("備考", None),
    )),
    "deliveries": ("納品明細", "delivery", ()),
    # 単価はDBに持たない(見積金額の自動計算は対象外)ので、列見出しだけのシートになる
    "prices": ("単価表", "list", (
        ("品目コード", None), ("区分", None), ("品目名", None), ("仕様", None),
        ("単位", None), ("単価（税抜）", None), ("適用開始日", None), ("備考", None),
    )),
}


def ledger_rows(db, sheet, projects, schedule_rows):
    """一覧型シートの行(辞書の一覧)を返す。"""
    if sheet in ("intake", "orders"):
        overview = {project["id"]: project for project in projects}
        records = db.execute(
            """SELECT j.*, j.id AS project_id, date(j.created_at) AS received_on,
                      date(o.finished_at) AS ordered_on,
                      (SELECT r.confirmed_due_date FROM processes p JOIN requests r ON r.process_id = p.id
                       WHERE p.project_id = j.id AND p.revision = j.revision
                         AND p.step = 'due' AND r.status = 'accepted') AS confirmed_due_date
            FROM projects j
            LEFT JOIN processes o ON o.project_id = j.id AND o.revision = j.revision
                AND o.step = 'order' AND o.status = 'completed'
            WHERE (? = 'intake' OR o.id IS NOT NULL)
            ORDER BY j.id DESC""",
            (sheet,),
        )
        return [dict(row, project_status=overview[row["project_id"]]["status"]) for row in records]

    if sheet == "processes":
        return [
            dict(row, planned_start=row["planned_start"].replace("T", " "),
                 planned_end=row["planned_end"].replace("T", " "))
            for row in schedule_rows
        ]

    if sheet == "shipments":
        return db.execute(
            """SELECT j.*, s.id AS shipment_id, s.quantity AS shipped_quantity,
                      s.shipped_on, s.carrier, s.tracking_number
            FROM shipments s JOIN projects j ON j.id = s.project_id
            ORDER BY s.id DESC"""
        ).fetchall()

    return []


def quote_sheet(db, project):
    """見積書の中身。金額は持たないので空欄(見積金額の自動計算は対象外)。"""
    rows = db.execute(
        """SELECT p.step, date(p.finished_at) AS finished_on, r.kind, r.status,
                  r.confirmed_due_date, date(r.answered_at) AS answered_on
        FROM processes p LEFT JOIN requests r ON r.process_id = p.id
        WHERE p.project_id = ? AND p.revision = ? AND p.status = 'completed'
        ORDER BY p.id, r.id""",
        (project["id"], project["revision"]),
    ).fetchall()
    due = next((row for row in rows if row["step"] == "due" and row["status"] == "accepted"), None)
    quote = next((row for row in rows if row["step"] == "quote"), None)
    approval = next((row for row in rows if row["step"] == "approval" and row["status"] == "accepted"), None)
    if quote is None:
        discount_approval = ""
    elif approval:
        discount_approval = "承認済み"
    else:
        discount_approval = "不要"
    return {
        "customer_name": project["customer"], "quote_no": None,
        "issued_date": quote["finished_on"] if quote else None,
        "answered_date": due["confirmed_due_date"] if due else None,
        "issuer": None, "valid_until": None, "discount_approval": discount_approval,
        "approver": f"経理 {approval['answered_on']}" if approval else None,
        "lines": [], "subtotal": None, "discount": None, "net_total": None,
        "tax_rate": None, "tax": None, "total": None,
    }


def delivery_sheet(db, shipment_id):
    """出荷1件分の納品明細。分納は扱わないので、前回までの累計は0。"""
    row = db.execute(
        """SELECT j.*, s.quantity AS shipped_quantity, s.shipped_on,
                  date(d.finished_at) AS delivered_on
        FROM shipments s JOIN projects j ON j.id = s.project_id
        LEFT JOIN processes d ON d.project_id = j.id AND d.revision = j.revision
            AND d.step = 'delivery' AND d.status = 'completed'
        WHERE s.id = ?""",
        (shipment_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "customer_name": row["customer"], "issuer": None,
        "lines": [{
            "order_no": row["order_number"], "product": row["product"], "spec": row["specifications"],
            "order_quantity": row["quantity"], "this_quantity": row["shipped_quantity"],
            "previous_total": 0, "remaining": row["quantity"] - row["shipped_quantity"],
            "delivery_date": row["delivered_on"] or row["shipped_on"], "next_date": None, "note": row["note"],
        }],
    }
