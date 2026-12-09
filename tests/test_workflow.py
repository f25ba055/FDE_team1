from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app import create_app
from database import open_database


class WorkflowTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "workflow.db"
        self.config = {"TESTING": True, "DATABASE": self.database}
        self.client = create_app(self.config).test_client()
        self.fields = {
            "customer": "架空の顧客",
            "product": "検証用パンフレット",
            "specifications": "A4・両面カラー",
            "quantity": "100",
            "requested_due_date": "2027-01-15",
        }

    def query(self, sql, *parameters):
        db = open_database(self.database)
        try:
            return db.execute(sql, parameters).fetchone()
        finally:
            db.close()

    def post(self, path, expected=303, **fields):
        response = self.client.post(path, data=fields)
        self.assertEqual(response.status_code, expected, path)
        return response

    def project(self):
        return self.post("/projects", **self.fields).location

    def department(self, department):
        self.post("/department", department=department)

    def process_id(self, project):
        return self.query(
            """SELECT id FROM processes
            WHERE project_id = ? AND status IN ('waiting', 'in_progress')""",
            int(project.rsplit("/", 1)[1]),
        )["id"]

    def pending(self, project):
        row = self.query(
            "SELECT id FROM requests WHERE process_id = ? AND status = 'pending'",
            self.process_id(project),
        )
        return f"/requests/{row['id']}/answer"

    def progress(self, project, action, expected=303, **fields):
        process_id = fields.pop("process_id", None) or self.process_id(project)
        return self.post(f"{project}/progress", expected, process_id=process_id, action=action, **fields)

    def confirm_due(self, project):
        self.department("production")
        self.post(self.pending(project), decision="accepted", confirmed_due_date="2027-01-16")
        self.department("sales")

    def test_four_departments_can_complete_delivery_and_restart(self):
        project = self.project()
        self.confirm_due(project)
        self.progress(project, "quote", approval="required", message="値引きを確認してください")
        self.department("accounting")
        self.assertIn("受信未対応 1 件", self.client.get("/requests").text)
        self.post(self.pending(project), decision="accepted")
        self.department("sales")
        self.progress(project, "order", order_number="TEST-100", delivery_address="架空の納品先")
        self.department("production")
        self.progress(project, "finish_production", 409)
        self.progress(project, "start_production")
        self.progress(project, "start_production", 409)
        self.progress(project, "finish_production")
        self.department("shipping")
        previous_process = self.process_id(project)
        self.progress(project, "ship", 400, quantity="99", shipped_on="2027-01-15")
        self.assertEqual(self.query("SELECT COUNT(*) FROM shipments")[0], 0)
        self.progress(project, "ship", quantity="100", shipped_on="2027-01-15", carrier="架空配送")
        self.progress(project, "ship", 409, process_id=previous_process, quantity="100", shipped_on="2027-01-15")
        self.department("sales")
        self.progress(project, "deliver")
        restarted = create_app(self.config).test_client()
        page = restarted.get(project).text
        self.assertIn("納品完了", page)
        self.assertIn("架空配送", page)
        self.assertEqual(self.query("SELECT COUNT(*) FROM shipments")[0], 1)
        self.assertEqual(self.query("SELECT COUNT(*) FROM projects")[0], 2)
        self.assertEqual(self.query("PRAGMA integrity_check")[0], "ok")
        self.assertIsNone(self.query("PRAGMA foreign_key_check"))

    def test_returned_requests_can_be_retried(self):
        project = self.project()
        first_request = self.pending(project)
        self.department("production")
        self.post(first_request, 400, decision="returned")
        self.post(first_request, decision="returned", response="用紙を再確認してください")
        self.department("sales")
        self.assertIn("営業の対応待ち", self.client.get(project).text)
        self.progress(project, "retry_due", request_id=first_request.split("/")[2], message="用紙を確認しました")
        self.confirm_due(project)
        self.progress(project, "quote", approval="required", message="値引きを確認してください")
        self.department("accounting")
        self.post(self.pending(project), decision="returned", response="理由を追記してください")
        self.department("sales")
        page = self.client.get(project).text
        self.assertIn("見積内容の確定", page)
        self.assertIn("理由を追記してください", page)

    def test_project_changes_invalidate_prior_requests_and_approvals(self):
        project = self.project()
        old_confirmation = self.pending(project)
        self.post(f"{project}/edit", revision=1, **dict(self.fields, specifications="A4・片面カラー"))
        self.department("production")
        self.post(old_confirmation, 409, decision="accepted", confirmed_due_date="2027-01-16")
        self.confirm_due(project)
        self.progress(project, "quote", approval="required", message="値引きを確認してください")
        self.department("accounting")
        self.post(self.pending(project), decision="accepted")
        self.department("sales")
        old_process = self.process_id(project)
        self.post(f"{project}/edit", revision=2, **dict(self.fields, specifications="A3・両面カラー"))
        self.progress(project, "order", 409, process_id=old_process, order_number="TEST", delivery_address="架空")
        self.post(f"{project}/edit", 409, revision=2, **self.fields)
        page = self.client.get(project).text
        self.assertIn("A3・両面カラー", page)
        self.assertIn("旧版 2", page)
        self.assertIn("制作の対応待ち", page)
        self.assertIn("回答待ち", page)
        self.confirm_due(project)
        self.progress(project, "quote", approval="not_required")
        self.assertIn("受注登録", self.client.get(project).text)
        self.assertIn("見積承認（対象外）", self.client.get(project).text)
        self.assertIn("<td>対象外</td>", self.client.get("/flow").text)

    def test_invalid_form_data_and_other_departments_cannot_change_project(self):
        self.post("/projects", 400, **dict(self.fields, quantity="0"))
        self.post("/projects", 400, **dict(self.fields, requested_due_date="2027-02-30"))
        project = self.project()
        pending = self.pending(project)
        self.post(pending, 403, decision="accepted", confirmed_due_date="2027-01-16")
        self.department("production")
        self.post("/projects", 403, **self.fields)
        self.post(f"{project}/edit", 403, revision=1, **self.fields)
        self.assertEqual(self.pending(project), pending)
        self.assertEqual(self.query("SELECT COUNT(*) FROM projects")[0], 2)

    def test_ids_outside_sqlite_range_return_not_found(self):
        for invalid_id in ("0", str(2**63), "9" * 5000):
            with self.subTest(length=len(invalid_id)):
                self.assertEqual(self.client.get(f"/projects/{invalid_id}").status_code, 404)
                self.post(f"/projects/{invalid_id}/edit", 404)
                self.post(f"/projects/{invalid_id}/progress", 404)
                self.post(f"/requests/{invalid_id}/answer", 404)
        response = self.post("/department", department="production", project_id=str(2**63))
        self.assertEqual(response.location, "/")

    def test_ui_field_names_and_navigation_use_stored_data(self):
        response = self.post(
            "/projects", customer_name="画面確認用顧客", product="画面確認用冊子",
            spec="A4 中綴じ", quantity="200", due_date="2027-01-20", note="表紙のみカラー",
        )
        project = response.location
        self.assertIn("表紙のみカラー", self.client.get(project).text)
        for path in ("/work", "/flow", "/schedule", "/ledgers", f"{project}/work_order"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)
        for sheet in ("intake", "orders", "quotes", "work_orders", "processes", "shipments", "deliveries", "prices"):
            with self.subTest(sheet=sheet):
                self.assertEqual(self.client.get(f"/ledgers?sheet={sheet}").status_code, 200)
        self.assertIn("表紙のみカラー", self.client.get("/ledgers?sheet=intake").text)
        self.assertIn("A4 中綴じ", self.client.get(f"{project}/work_order").text)
        response = self.post("/department", department="制作", page="requests_page")
        self.assertEqual(response.location, "/requests")
        self.assertIn("画面確認用冊子", self.client.get("/requests").text)
        self.post(self.pending(project), result="answered", confirmed_due_date="2027-01-21")
        self.assertIn("2027-01-21", self.client.get("/ledgers?sheet=intake").text)
        self.assertEqual(self.client.get("/ledgers?sheet=unknown").status_code, 404)

    def test_production_schedule_is_planned_by_production_and_shown_on_schedule(self):
        project = self.project()
        plan = dict(process_name="印刷", facility="架空の印刷機", person="架空の担当",
                    planned_start="2027-01-10T09:00", planned_end="2027-01-11T17:00")
        self.department("production")
        self.post(f"{project}/schedules", 409, **plan)
        self.department("sales")
        self.confirm_due(project)
        self.progress(project, "quote", approval="not_required")
        self.progress(project, "order", order_number="TEST-200", delivery_address="架空の納品先")
        self.assertIn("工程予定がまだ入っていない案件", self.client.get("/schedule").text)
        self.post(f"{project}/schedules", 403, **plan)
        self.department("production")
        self.post(f"{project}/schedules", 400, **dict(plan, planned_end="2027-01-10T08:00"))
        self.post(f"{project}/schedules", 400, **dict(plan, process_name="未定義の工程"))
        self.post(f"{project}/schedules", **plan)
        page = self.client.get("/schedule").text
        self.assertIn("架空の印刷機", page)
        self.assertNotIn("工程予定がまだ入っていない案件", page)
        self.assertIn("2027-01-10 09:00", self.client.get("/ledgers?sheet=processes").text)
        schedule_id = self.query("SELECT id FROM schedules")["id"]
        self.progress(project, "start_production")
        self.assertIn("作業中", self.client.get("/schedule").text)
        self.post(f"/schedules/{schedule_id}/delete")
        self.assertEqual(self.query("SELECT COUNT(*) FROM schedules")[0], 0)

    def test_notification_links_to_the_answer_section(self):
        project = self.project()
        self.department("production")
        page = self.client.get("/").text
        self.assertIn(f'{project}#answer"', page)
        self.assertIn('id="answer"', self.client.get(project).text)

    def test_existing_database_gains_note_without_resetting_its_projects(self):
        previous_database = self.database.parent / "previous.db"
        db = open_database(previous_database)
        try:
            db.executescript("""
                CREATE TABLE projects (
                    id INTEGER PRIMARY KEY, customer TEXT NOT NULL, product TEXT NOT NULL,
                    specifications TEXT NOT NULL, quantity INTEGER NOT NULL, requested_due_date TEXT NOT NULL,
                    order_number TEXT, delivery_address TEXT, revision INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO projects (id, customer, product, specifications, quantity, requested_due_date)
                VALUES (10, '以前の顧客', '以前の案件', 'A4', 50, '2027-01-10');
            """)
        finally:
            db.close()
        config = dict(self.config, DATABASE=previous_database, SEED_DEMO_DATA=False)
        for _ in range(2):
            client = create_app(config).test_client()
            self.assertIn("以前の案件", client.get("/ledgers").text)
        db = open_database(previous_database)
        try:
            self.assertEqual([tuple(row) for row in db.execute("SELECT id, note FROM projects")], [(10, "")])
        finally:
            db.close()
