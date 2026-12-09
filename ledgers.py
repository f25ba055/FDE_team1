# The column order follows the paper/Excel templates. Keys of None are blank columns.
SHEETS = {
    "intake": ("受付台帳", (
        ("受付番号", "project_id"), ("受付日", "received_on"), ("顧客名", "customer"),
        ("営業担当", None), ("商品名", "product"), ("部数", "quantity"), ("用紙", None),
        ("希望納期", "requested_due_date"), ("回答納期", "confirmed_due_date"),
        ("状況", "project_status"), ("備考", "note"),
    )),
    "orders": ("受注台帳", (
        ("受注番号", "order_number"), ("受付番号", "project_id"), ("見積番号", None),
        ("受注日", "ordered_on"), ("顧客名", "customer"), ("営業担当", None),
        ("商品名", "product"), ("部数", "quantity"), ("用紙", None), ("仕様", "specifications"),
        ("確定納期", "confirmed_due_date"), ("入稿データ名", None), ("納品先", "delivery_address"),
        ("備考", "note"),
    )),
    "processes": ("工程表", (
        ("受注番号", "order_number"), ("案件名", "product"), ("工程区分", "process_name"),
        ("設備・外注先", None), ("担当者", None), ("予定開始日時", None), ("予定終了日時", None),
        ("実績終了日時", "finished_at"), ("状況", "process_status"), ("備考", None),
    )),
    "shipments": ("出荷台帳", (
        ("出荷番号", "shipment_id"), ("受注番号", "order_number"), ("出荷日", "shipped_on"),
        ("顧客名", "customer"), ("納品先", "delivery_address"), ("商品名", "product"),
        ("分納回", None), ("実出荷数", "shipped_quantity"), ("配送業者", "carrier"),
        ("追跡番号", "tracking_number"), ("備考", None),
    )),
    "deliveries": ("納品明細", (
        ("受注番号", "order_number"), ("商品名", "product"), ("仕様", "specifications"),
        ("受注部数", "quantity"), ("今回納品数", "shipped_quantity"),
        ("前回までの累計納品数", "previous_quantity"), ("残数", "remaining"),
        ("納品日", "delivered_on"), ("次回予定日", None), ("備考", "note"),
    )),
}


def ledger_rows(db, sheet, projects, steps, process_status):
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
        records = db.execute(
            """SELECT o.project_id AS ordered, j.order_number, j.product, p.step, p.status,
                      CASE WHEN p.status = 'completed' THEN p.finished_at END AS finished_at
            FROM processes p JOIN projects j ON j.id = p.project_id AND j.revision = p.revision
            LEFT JOIN processes o ON o.project_id = j.id AND o.revision = j.revision
                AND o.step = 'order' AND o.status = 'completed'
            ORDER BY p.id DESC"""
        )
        return [
            dict(row, order_number=row["order_number"] if row["ordered"] else None,
                 process_name=steps[row["step"]][0], process_status=process_status[row["status"]])
            for row in records
        ]

    return db.execute(
        """SELECT j.*, s.id AS shipment_id, s.quantity AS shipped_quantity,
                  s.shipped_on, s.carrier, s.tracking_number,
                  date(d.finished_at) AS delivered_on, 0 AS previous_quantity,
                  j.quantity - s.quantity AS remaining
        FROM shipments s JOIN projects j ON j.id = s.project_id
        LEFT JOIN processes d ON d.project_id = j.id AND d.revision = j.revision
            AND d.step = 'delivery' AND d.status = 'completed'
        WHERE (? = 'shipments' OR d.id IS NOT NULL)
        ORDER BY s.id DESC""",
        (sheet,),
    ).fetchall()
