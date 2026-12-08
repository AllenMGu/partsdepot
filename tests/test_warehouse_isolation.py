"""Fresh SQLite integration checks for warehouse-scoped catalogs and roles."""
import io
import json
import os
import tempfile
import unittest

from fastapi.testclient import TestClient

_db = tempfile.TemporaryDirectory(prefix="partsdepot-scope-")
os.environ["DATABASE_URL"] = "sqlite:///" + _db.name + "/scope.db"
os.environ["SECRET_KEY"] = "test-scope-secret"
os.environ["ADMIN_USERNAME"] = "scope-admin"
os.environ["ADMIN_PASSWORD"] = "Scope-Test-Pass!"

from main import app  # noqa: E402 - environment must precede application import


class WarehouseIsolationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        cls.admin = cls._login("scope-admin", "Scope-Test-Pass!")
        cls.admin_id = cls.admin["user"]["id"]
        cls.wh1 = cls._call("POST", "/warehouses/", {"code": "S1", "name": "工程"})["id"]
        cls.wh2 = cls._call("POST", "/warehouses/", {"code": "S2", "name": "行政"})["id"]
        cls._call("POST", f"/users/{cls.admin_id}/switch-warehouse?warehouse_id={cls.wh1}")
        cls.loc1 = cls._call("POST", "/locations/", {"warehouse_id": cls.wh1, "location_code": "S-L1", "name": "一号库位"})["id"]
        cls.loc2 = cls._call("POST", "/locations/", {"warehouse_id": cls.wh2, "location_code": "S-L2", "name": "二号库位"})["id"]
        cls.g1 = cls._call("POST", "/goods/", {"barcode": "SAME", "name": "工程耗材", "price": 3})["id"]
        cls._call("POST", f"/users/{cls.admin_id}/switch-warehouse?warehouse_id={cls.wh2}")
        cls.g2 = cls._call("POST", "/goods/", {"barcode": "SAME", "name": "行政用品", "price": 8})["id"]
        cls._call("POST", f"/users/{cls.admin_id}/switch-warehouse?warehouse_id={cls.wh1}")
        cls.supervisor = cls._call("POST", "/users/", {"username": "scope-supervisor", "password": "password2", "full_name": "仓库主管", "role": "supervisor", "warehouse_ids": [cls.wh1]})["id"]
        cls.viewer = cls._call("POST", "/users/", {"username": "scope-viewer", "password": "password2", "full_name": "普通员工", "role": "viewer", "warehouse_ids": [cls.wh1]})["id"]
        cls.supervisor_auth = cls._login("scope-supervisor", "password2")["access_token"]
        cls.viewer_auth = cls._login("scope-viewer", "password2")["access_token"]

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        _db.cleanup()

    @classmethod
    def _login(cls, username, password):
        resp = cls.client.post("/api/token", data={"username": username, "password": password})
        assert resp.status_code == 200, resp.text
        return resp.json()

    @classmethod
    def _call(cls, method, path, payload=None, auth=None, expected=200):
        headers = {"Authorization": "Bearer " + (auth or cls.admin["access_token"])}
        resp = cls.client.request(method, "/api" + path, json=payload, headers=headers)
        assert resp.status_code == expected, (method, path, resp.status_code, resp.text)
        return resp.json()

    def test_duplicate_barcode_and_catalog_scope(self):
        self.assertNotEqual(self.g1, self.g2)
        rows = self._call("GET", "/goods/", auth=self.supervisor_auth)
        self.assertEqual([g["name"] for g in rows], ["工程耗材"])
        viewer_rows = self._call("GET", "/goods/", auth=self.viewer_auth)
        self.assertIsNone(viewer_rows[0]["price"])
        self._call("GET", f"/goods/{self.g2}", auth=self.supervisor_auth, expected=404)
        self._call("PUT", f"/goods/{self.g2}", {"name": "越权"}, auth=self.supervisor_auth, expected=404)
        self._call("POST", "/goods/", {"warehouse_id": self.wh2, "barcode": "OTHER", "name": "越权"}, auth=self.supervisor_auth, expected=403)
        self._call("POST", "/goods/", {"barcode": "SAME", "name": "重复"}, auth=self.supervisor_auth, expected=400)

    def test_supervisor_can_delete_other_users_draft_order(self):
        """2026-12 反馈：同仓主管可删除本仓库任意草稿单（跨人协作），操作员/访客仍受限。

        背景：出库单删除原为"仅创建人或管理员"，同仓库主管看到他人草稿单的删除按钮却报 403。
        """
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")
        a = self._call("POST", "/outbound-orders/", {"customer": "主管删单验证A"})
        b = self._call("POST", "/outbound-orders/", {"customer": "主管删单验证B"})
        self.assertNotEqual(a["operator_id"], self.supervisor)   # 创建人不是主管本人
        # 主管删除他人草稿 → 允许
        self._call("DELETE", f"/outbound-orders/{a['id']}", auth=self.supervisor_auth)
        # 访客无库存操作权限 → 403
        self._call("DELETE", f"/outbound-orders/{b['id']}", auth=self.viewer_auth, expected=403)
        # 管理员清理
        self._call("DELETE", f"/outbound-orders/{b['id']}")

    def test_supervisor_cannot_delete_draft_in_other_warehouse(self):
        """跨仓保护：主管只能删自己仓库的草稿单，他仓库仍 403。"""
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh2}")
        other = self._call("POST", "/outbound-orders/", {"customer": "跨仓删单验证"})
        self._call("DELETE", f"/outbound-orders/{other['id']}", auth=self.supervisor_auth, expected=403)
        self._call("DELETE", f"/outbound-orders/{other['id']}")
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")

    def test_legacy_request_item_uses_the_only_active_warehouse(self):
        req = self._call("POST", "/requests/", {"applicant_name": "历史申请", "description": "未指定仓库"}, expected=201)
        path = f"/requests/{req['id']}/items"
        self._call("POST", path, {"barcode": "SAME", "quantity": 1}, expected=400)
        self._call("PUT", f"/warehouses/{self.wh2}", {"is_active": False})
        try:
            item = self._call("POST", path, {"barcode": "SAME", "quantity": 1})
            self.assertEqual(item["name"], "工程耗材")
            edited = self._call("PUT", f"{path}/{item['id']}", {"barcode": "SAME", "quantity": 2})
            self.assertEqual(edited["quantity"], 2)
        finally:
            self._call("PUT", f"/warehouses/{self.wh2}", {"is_active": True})

    def test_stale_tab_cannot_write_to_changed_warehouse(self):
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh2}")
        try:
            # A tab still showing warehouse 1 sends its displayed warehouse explicitly.
            self._call("POST", "/goods/", {"warehouse_id": self.wh1, "barcode": "STALE-TAB", "name": "旧页面"}, expected=403)
            response = self.client.post(f"/api/goods/import?warehouse_id={self.wh1}",
                                        files={"file": ("goods.xlsx", b"unused")},
                                        headers={"Authorization": "Bearer " + self.admin["access_token"]})
            self.assertEqual(response.status_code, 403)
            self.assertEqual(self._call("GET", f"/goods/?warehouse_id={self.wh1}")[0]["name"], "工程耗材")
            self.assertEqual(self._call("GET", f"/goods/?warehouse_id={self.wh2}")[0]["name"], "行政用品")
            self.assertEqual(len(self._call("GET", "/goods/")), 1)
            # A request for another granted warehouse can still search its own catalog.
            self._call("GET", f"/goods/?warehouse_id={self.wh2}", auth=self.supervisor_auth, expected=403)
        finally:
            self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")

    def test_lists_follow_current_warehouse(self):
        # 复核问题（2026-11）：多仓用户在页面切换到某仓库后，列表数据必须只属于
        # 当前仓库——此前库存、库位、出入库单、盘点单、申请单按"授权仓库集合"返回，
        # 切换仓库后仍同时看到两个仓库的数据。
        both_id = self._call("POST", "/users/", {
            "username": "scope-both", "password": "password2", "full_name": "双仓主管",
            "role": "supervisor", "warehouse_ids": [self.wh1, self.wh2],
        })["id"]
        both = self._login("scope-both", "password2")
        both_auth = both["access_token"]
        self.assertEqual(both["user"]["current_warehouse_id"], self.wh1)
        locs = {self.wh1: "S-L1", self.wh2: "S-L2"}
        base = {}
        for wid in (self.wh1, self.wh2):
            self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={wid}")
            base[wid] = sum(r["quantity"] for r in self._call("GET", "/stock/"))
        try:
            for wid, qty in ((self.wh1, 3), (self.wh2, 5)):
                self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={wid}")
                order = self._call("POST", "/inbound-orders/", {"supplier": f"列表测试入库-{wid}"})
                self._call("POST", f"/inbound-orders/{order['id']}/items",
                           {"goods_barcode": "SAME", "location_code": locs[wid], "quantity": qty})
                self._call("POST", f"/inbound-orders/{order['id']}/submit")
                out = self._call("POST", "/outbound-orders/", {"customer": f"列表测试出库-{wid}"})
                self._call("POST", f"/outbound-orders/{out['id']}/items",
                           {"goods_barcode": "SAME", "location_code": locs[wid], "quantity": 1})
                self._call("POST", f"/outbound-orders/{out['id']}/submit")
                self._call("POST", "/check-orders/", {"warehouse_id": wid})
            for wid in (self.wh1, self.wh2):
                resp = self.client.post("/api/requests/", json={
                    "applicant_name": f"列表测试申请-{wid}", "description": "多仓列表范围",
                    "warehouse_id": wid, "items": [{"barcode": "SAME", "quantity": 1}],
                }, headers={"X-Real-IP": f"198.51.100.{60 + wid}"})
                self.assertEqual(resp.status_code, 201, resp.text)

            def assert_scoped(path, wid, extract=lambda rows: rows):
                rows = extract(self._call("GET", path, auth=both_auth))
                self.assertTrue(rows, f"{path} 在仓库 {wid} 应有数据")
                for row in rows:
                    self.assertEqual(row["warehouse_id"], wid, f"{path} 混入其它仓库：{row}")

            # 当前 wh1：所有列表仅 wh1
            assert_scoped("/stock/", self.wh1)
            assert_scoped("/locations/", self.wh1)
            assert_scoped("/inbound-orders/", self.wh1)
            assert_scoped("/outbound-orders/", self.wh1)
            assert_scoped("/check-orders/", self.wh1, lambda r: r["data"])
            assert_scoped("/requests/", self.wh1)
            stock1 = self._call("GET", "/stock/", auth=both_auth)
            self.assertEqual(sum(r["quantity"] for r in stock1), base[self.wh1] + 2.0)  # 3 入 - 1 出
            # 切到 wh2：所有列表仅 wh2
            self._call("POST", f"/users/{both_id}/switch-warehouse?warehouse_id={self.wh2}", auth=both_auth)
            assert_scoped("/stock/", self.wh2)
            assert_scoped("/locations/", self.wh2)
            assert_scoped("/inbound-orders/", self.wh2)
            assert_scoped("/outbound-orders/", self.wh2)
            assert_scoped("/check-orders/", self.wh2, lambda r: r["data"])
            assert_scoped("/requests/", self.wh2)
            stock2 = self._call("GET", "/stock/", auth=both_auth)
            self.assertEqual(sum(r["quantity"] for r in stock2), base[self.wh2] + 4.0)  # 5 入 - 1 出
            # 显式 warehouse_id 仍可查询已授权仓库（单据表单/导出等场景）
            rows = self._call("GET", f"/stock/?warehouse_id={self.wh1}", auth=both_auth)
            self.assertEqual({r["warehouse_id"] for r in rows}, {self.wh1})
            # 管理员同样按当前仓库查看，不并列两个仓库
            for wid in (self.wh1, self.wh2):
                self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={wid}")
                for path in ("/stock/", "/inbound-orders/", "/outbound-orders/"):
                    for row in self._call("GET", path):
                        self.assertEqual(row["warehouse_id"], wid, f"管理员 {path} 混入其它仓库")
        finally:
            self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")
            self._call("DELETE", f"/users/{both_id}")

    def test_public_application_uses_selected_warehouse(self):
        headers = {"X-Real-IP": "198.51.100.22"}
        for wid, expected in [(self.wh1, "工程耗材"), (self.wh2, "行政用品")]:
            resp = self.client.get("/api/public/goods-search", params={"q": "SAME", "warehouse_id": wid}, headers=headers)
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual([g["name"] for g in resp.json()], [expected])
        resp = self.client.get("/api/public/goods-search", params={"q": "SAME"}, headers=headers)
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/api/requests/", json={"applicant_name": "员工", "contact": "", "description": "测试", "warehouse_id": self.wh1,
                                                         "items": [{"barcode": "SAME", "quantity": 1}]}, headers={"X-Real-IP": "198.51.100.23"})
        self.assertEqual(resp.status_code, 201, resp.text)
        rows = self._call("GET", "/requests/", auth=self.supervisor_auth)
        self.assertTrue(any(r["id"] == resp.json()["id"] for r in rows))
        self.__class__.request_id = resp.json()["id"]

    def test_scan_and_role_boundary(self):
        self._call("POST", "/inventory/scan", {"goods_barcode": "SAME", "location_code": "S-L1", "type": "入库", "quantity": 2}, auth=self.supervisor_auth)
        self._call("POST", "/inventory/scan", {"goods_barcode": "SAME", "location_code": "S-L1", "type": "入库", "quantity": 1}, auth=self.viewer_auth, expected=403)
        self._call("POST", "/inventory/scan", {"goods_barcode": "SAME", "location_code": "S-L2", "type": "入库", "quantity": 1}, auth=self.supervisor_auth, expected=403)
        self._call("POST", "/goods/", {"barcode": "VIEW", "name": "越权"}, auth=self.viewer_auth, expected=403)
        result = self._call("POST", f"/requests/{self.request_id}/status", {"status": "approved"}, auth=self.supervisor_auth)
        self.assertEqual(result["status"], "approved")
        stock = self._call("GET", "/stock/", auth=self.viewer_auth)
        self.assertEqual({r["warehouse_id"] for r in stock}, {self.wh1})
        self.assertTrue(all(r["goods_price"] is None for r in stock))
        self._call("GET", "/outbound-orders/", auth=self.viewer_auth, expected=403)

    def test_delete_goods_blocked_by_pending_request(self):
        # 审核 P1：新货物（无库存）被同仓待审批申请引用时，删除必须被拒绝；
        # 申请进入终态（驳回）后删除放行。
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")
        gid = self._call("POST", "/goods/", {"barcode": "PENDING-REF", "name": "待审批引用货物"})["id"]
        req = self._call("POST", "/requests/", {
            "applicant_name": "删除拦截测试", "description": "待审批引用", "warehouse_id": self.wh1,
            "items": [{"barcode": "PENDING-REF", "quantity": 1}],
        }, expected=201)
        resp = self.client.delete("/api/goods/" + str(gid), headers={"Authorization": "Bearer " + self.admin["access_token"]})
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertIn("待审批申请", resp.json()["detail"])
        self._call("POST", f"/requests/{req['id']}/status", {"status": "rejected"})
        self._call("DELETE", f"/goods/{gid}")

    def test_single_scan_bound_to_selected_warehouse(self):
        # 审核 P1：多仓授权用户当前选中 wh1，扫描 wh2 库位必须拒绝（与批量扫码一致）；
        # 切到正确仓库后放行；仓库停用后单次扫码与扫码盘点都拒绝写入。
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")
        self._call("POST", "/inventory/scan",
                   {"goods_barcode": "SAME", "location_code": "S-L2", "type": "入库", "quantity": 1},
                   expected=400)
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh2}")
        self._call("POST", "/inventory/scan",
                   {"goods_barcode": "SAME", "location_code": "S-L2", "type": "入库", "quantity": 1})
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")
        self._call("PUT", f"/warehouses/{self.wh1}", {"is_active": False})
        try:
            self._call("POST", "/inventory/scan",
                       {"goods_barcode": "SAME", "location_code": "S-L1", "type": "入库", "quantity": 1}, expected=400)
            self._call("POST", "/check/scan",
                       {"goods_barcode": "SAME", "location_code": "S-L1", "check_quantity": 1}, expected=400)
        finally:
            self._call("PUT", f"/warehouses/{self.wh1}", {"is_active": True})
        # 停用期间当前仓库已被同步重指/清空（评审第 6 轮 P2），启用后须显式切回 wh1
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")
        self._call("POST", f"/users/{self.supervisor}/switch-warehouse?warehouse_id={self.wh1}")
        self._call("POST", f"/users/{self.viewer}/switch-warehouse?warehouse_id={self.wh1}")
        self._call("POST", "/inventory/scan",
                   {"goods_barcode": "SAME", "location_code": "S-L1", "type": "入库", "quantity": 1})

    def test_supervisor_cannot_handle_other_warehouse_request(self):
        resp = self.client.post("/api/requests/", json={
            "applicant_name": "跨仓申请", "description": "行政仓申请", "warehouse_id": self.wh2,
            "items": [{"barcode": "SAME", "quantity": 1}],
        }, headers={"X-Real-IP": "198.51.100.24"})
        self.assertEqual(resp.status_code, 201, resp.text)
        request_id = resp.json()["id"]
        rows = self._call("GET", "/requests/", auth=self.supervisor_auth)
        self.assertNotIn(request_id, [row["id"] for row in rows])
        self._call("POST", f"/requests/{request_id}/status", {"status": "approved"},
                   auth=self.supervisor_auth, expected=403)

    def test_update_barcode_blocked_by_pending_request(self):
        # 评审 P1：货物被同仓待审批申请引用时改条码会让审批按旧条码找不到档案而卡死；
        # 必须 409 拒绝且档案不变；申请进入终态（驳回）后改条码放行。
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")
        gid = self._call("POST", "/goods/", {"barcode": "RENAME-OLD", "name": "改条码货物"})["id"]
        req = self._call("POST", "/requests/", {
            "applicant_name": "改条码拦截测试", "description": "待审批引用", "warehouse_id": self.wh1,
            "items": [{"barcode": "RENAME-OLD", "quantity": 1}],
        }, expected=201)
        resp = self.client.put(f"/api/goods/{gid}", json={"barcode": "RENAME-NEW"},
                               headers={"Authorization": "Bearer " + self.admin["access_token"]})
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertIn("待审批申请", resp.json()["detail"])
        self.assertEqual(self._call("GET", f"/goods/{gid}")["barcode"], "RENAME-OLD")
        # 仅改名等非条码字段不受拦截
        self._call("PUT", f"/goods/{gid}", {"name": "改条码货物-改名称"})
        self._call("POST", f"/requests/{req['id']}/status", {"status": "rejected"})
        resp = self.client.put(f"/api/goods/{gid}", json={"barcode": "RENAME-NEW"},
                               headers={"Authorization": "Bearer " + self.admin["access_token"]})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["barcode"], "RENAME-NEW")
        self._call("DELETE", f"/goods/{gid}")

    def test_admin_role_change_keeps_warehouse_switch(self):
        # 评审 P2：普通用户升为管理员后，仓库列表显示全部仓库，切仓不得被
        # user_warehouses 关联表卡住（403）；降回后未授权仓库仍拒绝。
        op_id = self._call("POST", "/users/", {
            "username": "scope-promo", "password": "password2", "full_name": "待晋升用户",
            "role": "operator", "warehouse_ids": [self.wh1],
        })["id"]
        # 升级前（operator）：未授权的 wh2 切换被拒
        self._call("POST", f"/users/{op_id}/switch-warehouse?warehouse_id={self.wh2}", expected=403)
        # 升为 admin（不补仓库授权）
        self._call("PUT", f"/users/{op_id}", {"role": "admin"})
        # 登录快照（桌面 Web / H5 仓库列表的数据源）须包含全部启用仓库
        login = self._login("scope-promo", "password2")
        self.assertEqual(sorted(w["id"] for w in login["user"]["warehouses"]), sorted([self.wh1, self.wh2]))
        auth = login["access_token"]
        rows = self._call("GET", f"/users/{op_id}/warehouses", auth=auth)
        self.assertEqual(sorted(w["id"] for w in rows), sorted([self.wh1, self.wh2]))
        self._call("POST", f"/users/{op_id}/switch-warehouse?warehouse_id={self.wh2}", auth=auth)
        # 管理员在 wh2 时被降回 operator（只授权 wh1）：当前仓库必须重指回授权集
        self._call("PUT", f"/users/{op_id}", {"role": "operator"})
        login2 = self._login("scope-promo", "password2")
        self.assertEqual(login2["user"]["current_warehouse_id"], self.wh1)
        # 前端/服务端状态一致：货物查询正常（不再因"选中 wh2、授权 wh1"而 403）
        self._call("GET", "/goods/", auth=login2["access_token"])
        # 未授权的 wh2 切换仍被拒
        self._call("POST", f"/users/{op_id}/switch-warehouse?warehouse_id={self.wh2}", auth=auth, expected=403)
        self._call("DELETE", f"/users/{op_id}")

    def test_demote_admin_without_assignments_clears_current(self):
        # 评审 P2：管理员降为非管理员且没有任何仓库授权时，当前仓库须清空
        # （前端据此要求重新选择），而不是保留一个无权限的仓库。
        bare_id = self._call("POST", "/users/", {
            "username": "scope-bare", "password": "password2", "full_name": "无授权用户",
            "role": "operator", "warehouse_ids": [],
        })["id"]
        self._call("PUT", f"/users/{bare_id}", {"role": "admin"})
        auth = self._login("scope-bare", "password2")["access_token"]
        self._call("POST", f"/users/{bare_id}/switch-warehouse?warehouse_id={self.wh2}", auth=auth)
        self._call("PUT", f"/users/{bare_id}", {"role": "viewer"})
        login = self._login("scope-bare", "password2")
        self.assertIsNone(login["user"]["current_warehouse_id"])
        self.assertEqual(login["user"]["warehouses"], [])
        self._call("DELETE", f"/users/{bare_id}")

    def test_admin_unassigned_warehouse_order_flows(self):
        # 评审第 5 轮 P2：操作员升为管理员后，入库/出库单据写接口（创建、添加明细、提交）
        # 须遵循跨仓豁免——此前这些端点直接查询 UserWarehouse，管理员切换到未分配的
        # 启用仓库后建单 403。同时已分配仓库的普通员工写他仓单据仍须 403 且单据不变。
        op_id = self._call("POST", "/users/", {
            "username": "scope-rwop", "password": "password2", "full_name": "跨仓单据测试",
            "role": "operator", "warehouse_ids": [self.wh1],
        })["id"]
        op_auth = self._login("scope-rwop", "password2")["access_token"]
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh2}")
        try:
            # 管理员（已授权 wh2）建一张 wh2 空白入库单，作为普通员工的反向着陆点
            wh2_order = self._call("POST", "/inbound-orders/", {"supplier": "跨仓供应商", "remark": "p2"})
            self.assertEqual(wh2_order["warehouse_id"], self.wh2)
            # 普通员工（仅授权 wh1）写 wh2 单据：403，单据保持草稿、无明细（库存零变化）
            self._call("POST", f"/inbound-orders/{wh2_order['id']}/items",
                       {"goods_barcode": "SAME", "location_code": "S-L2", "quantity": 1},
                       auth=op_auth, expected=403)
            detail = self._call("GET", f"/inbound-orders/{wh2_order['id']}")
            self.assertEqual(detail["status"], "DRAFT")
            self.assertEqual(len(detail["items"]), 0)
            # 升为管理员（不补 wh2 授权）
            self._call("PUT", f"/users/{op_id}", {"role": "admin"})
            auth = self._login("scope-rwop", "password2")["access_token"]
            # 切到未分配的 wh2（第 3 轮规则）
            self._call("POST", f"/users/{op_id}/switch-warehouse?warehouse_id={self.wh2}", auth=auth)
            # 建入库单（修复前 403）→ 明细 → 提交 → wh2 库存增加
            inbound = self._call("POST", "/inbound-orders/", {"supplier": "未分配仓入库", "remark": "p2-in"},
                                 auth=auth)
            self.assertEqual(inbound["warehouse_id"], self.wh2)
            self._call("POST", f"/inbound-orders/{inbound['id']}/items",
                       {"goods_barcode": "SAME", "location_code": "S-L2", "quantity": 2}, auth=auth)
            self._call("POST", f"/inbound-orders/{inbound['id']}/submit", auth=auth)
            stock = self._call("GET", f"/stock/?goods_barcode=SAME&warehouse_id={self.wh2}", auth=auth)
            self.assertEqual(sum(r["quantity"] for r in stock), 2.0)
            # 建出库单 → 明细 → 提交 → wh2 库存减少
            outbound = self._call("POST", "/outbound-orders/", {"customer": "未分配仓出库", "remark": "p2-out"},
                                  auth=auth)
            self.assertEqual(outbound["warehouse_id"], self.wh2)
            self._call("POST", f"/outbound-orders/{outbound['id']}/items",
                       {"goods_barcode": "SAME", "location_code": "S-L2", "quantity": 1}, auth=auth)
            self._call("POST", f"/outbound-orders/{outbound['id']}/submit", auth=auth)
            stock = self._call("GET", f"/stock/?goods_barcode=SAME&warehouse_id={self.wh2}", auth=auth)
            self.assertEqual(sum(r["quantity"] for r in stock), 1.0)
            # 降回操作员：当前仓库（wh2）不在授权集内，须重指回 wh1
            self._call("PUT", f"/users/{op_id}", {"role": "operator"})
            self.assertEqual(self._login("scope-rwop", "password2")["user"]["current_warehouse_id"], self.wh1)
        finally:
            self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")
        self._call("DELETE", f"/inbound-orders/{wh2_order['id']}")
        self._call("DELETE", f"/users/{op_id}")

    def test_inactive_warehouse_switch_and_login_snapshot(self):
        # 评审第 5 轮 P2：所有角色都只能切换到已启用仓库；非管理员登录快照不含停用仓库；
        # 管理员降级时的备用仓库选择只用启用仓库（此前停用仓库仍可切换成功，
        # 随后货物/库存请求才被启用校验拒绝，前后端状态不一致）。
        wh3 = self._call("POST", "/warehouses/", {"code": "S3", "name": "停用测试"})["id"]
        self._call("POST", f"/users/{self.supervisor}/assign-warehouse?warehouse_id={wh3}")
        # 启用期间：登录快照含 wh3，可切换
        self.assertEqual(
            sorted(w["id"] for w in self._login("scope-supervisor", "password2")["user"]["warehouses"]),
            sorted([self.wh1, wh3]))
        # 停用 wh3
        self._call("PUT", f"/warehouses/{wh3}", {"is_active": False})
        # 登录快照不再包含停用仓库
        self.assertEqual(
            [w["id"] for w in self._login("scope-supervisor", "password2")["user"]["warehouses"]],
            [self.wh1])
        # 非管理员切换停用仓库：404（修复前 200 成功）
        sup_auth = self._login("scope-supervisor", "password2")["access_token"]
        self._call("POST", f"/users/{self.supervisor}/switch-warehouse?warehouse_id={wh3}",
                   auth=sup_auth, expected=404)
        # 管理员切换停用仓库同样拒绝
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={wh3}", expected=404)
        # 降级备用仓库选择只用启用仓库：
        # 主管升 admin → 切到（当时启用的）wh3 → 停用 wh3 → 降回 supervisor → 当前仓库重指回 wh1
        self._call("PUT", f"/warehouses/{wh3}", {"is_active": True})
        self._call("PUT", f"/users/{self.supervisor}", {"role": "admin"})
        try:
            admin_auth = self._login("scope-supervisor", "password2")["access_token"]
            self._call("POST", f"/users/{self.supervisor}/switch-warehouse?warehouse_id={wh3}", auth=admin_auth)
            self._call("PUT", f"/warehouses/{wh3}", {"is_active": False})
            self._call("PUT", f"/users/{self.supervisor}", {"role": "supervisor"})
            login = self._login("scope-supervisor", "password2")
            self.assertEqual(login["user"]["current_warehouse_id"], self.wh1)
            # 前端/服务端状态一致：货物查询正常
            self._call("GET", "/goods/", auth=login["access_token"])
        finally:
            self._call("DELETE", f"/users/{self.supervisor}/unassign-warehouse?warehouse_id={wh3}")
            self._call("DELETE", f"/users/{self.admin_id}/unassign-warehouse?warehouse_id={wh3}")
            self._call("PUT", f"/warehouses/{wh3}", {"is_active": False})

    def test_check_order_bound_to_current_warehouse(self):
        # 评审第 8 轮 P1：多仓用户切仓后，旧仓库的盘点单不能再查看/录入/完成，
        # 避免把盘点结果误写回旧仓库库存；切回后才可继续。
        op_id = self._call("POST", "/users/", {
            "username": "scope-chkop", "password": "password2", "full_name": "盘点切仓测试",
            "role": "operator", "warehouse_ids": [self.wh1, self.wh2],
        })["id"]
        auth = self._login("scope-chkop", "password2")["access_token"]
        self._call("POST", f"/users/{op_id}/switch-warehouse?warehouse_id={self.wh1}", auth=auth)
        order = self._call("POST", "/check-orders/", {"warehouse_id": self.wh1}, auth=auth)
        self._call("POST", "/check-orders/items/", {
            "header_id": order["id"], "goods_barcode": "SAME",
            "location_code": "S-L1", "check_quantity": 3}, auth=auth)
        # 切到 wh2：旧仓库盘点单"可只读"（授权+启用即可，保留跨仓查看/导出），
        # 但录入与完成必须拒绝（写操作须属于当前选择的仓库）
        self._call("POST", f"/users/{op_id}/switch-warehouse?warehouse_id={self.wh2}", auth=auth)
        detail = self._call("GET", f"/check-orders/{order['id']}", auth=auth)
        self.assertEqual(detail["header"]["warehouse_id"], self.wh1)
        export = self.client.get(f"/api/check-orders/{order['id']}/export",
                                 headers={"Authorization": "Bearer " + auth})
        self.assertEqual(export.status_code, 200, export.text[:200])
        self._call("POST", "/check-orders/items/", {
            "header_id": order["id"], "goods_barcode": "SAME",
            "location_code": "S-L1", "check_quantity": 4}, auth=auth, expected=400)
        self._call("POST", f"/check-orders/{order['id']}/complete", auth=auth, expected=400)
        # 旧页面跨仓创建盘点单同样拒绝
        self._call("POST", "/check-orders/", {"warehouse_id": self.wh1}, auth=auth, expected=400)
        # 只读详情仍受仓库授权约束：仅授权 wh2 的用户查看 wh1 盘点单 → 403
        other_id = self._call("POST", "/users/", {
            "username": "scope-chkother", "password": "password2", "full_name": "他仓只读测试",
            "role": "operator", "warehouse_ids": [self.wh2],
        })["id"]
        other_auth = self._login("scope-chkother", "password2")["access_token"]
        self._call("GET", f"/check-orders/{order['id']}", auth=other_auth, expected=403)
        self._call("DELETE", f"/users/{other_id}")
        # 切回 wh1 后恢复正常
        self._call("POST", f"/users/{op_id}/switch-warehouse?warehouse_id={self.wh1}", auth=auth)
        self._call("POST", "/check-orders/items/", {
            "header_id": order["id"], "goods_barcode": "SAME",
            "location_code": "S-L1", "check_quantity": 5}, auth=auth)
        self._call("POST", f"/check-orders/{order['id']}/complete", auth=auth)
        self._call("DELETE", f"/users/{op_id}")

    def test_order_list_returns_total_quantity(self):
        # 反馈（2026-11）：仪表盘“本月入库/出库量”应为明细数量合计，不是明细行数；
        # 列表接口返回 total_quantity（item_count 语义不变）。
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")
        inbound = self._call("POST", "/inbound-orders/", {"supplier": "数量合计测试"})
        self._call("POST", f"/inbound-orders/{inbound['id']}/items",
                   {"goods_barcode": "SAME", "location_code": "S-L1", "quantity": 2})
        self._call("POST", f"/inbound-orders/{inbound['id']}/items",
                   {"goods_barcode": "SAME", "location_code": "S-L1", "quantity": 3})
        self._call("POST", f"/inbound-orders/{inbound['id']}/submit")
        row = next(r for r in self._call("GET", "/inbound-orders/") if r["id"] == inbound["id"])
        self.assertEqual(row["item_count"], 2)
        self.assertEqual(row["total_quantity"], 5.0)

        out = self._call("POST", "/outbound-orders/", {"customer": "数量合计测试"})
        self._call("POST", f"/outbound-orders/{out['id']}/items",
                   {"goods_barcode": "SAME", "location_code": "S-L1", "quantity": 1})
        self._call("POST", f"/outbound-orders/{out['id']}/items",
                   {"goods_barcode": "SAME", "location_code": "S-L1", "quantity": 2})
        self._call("POST", f"/outbound-orders/{out['id']}/submit")
        row = next(r for r in self._call("GET", "/outbound-orders/") if r["id"] == out["id"])
        self.assertEqual(row["item_count"], 2)
        self.assertEqual(row["total_quantity"], 3.0)

    def test_outbound_item_auto_selects_location_from_stock(self):
        # 反馈（2026-11）：出库单库位不应强制手选——省略 location_code 时按库存自动
        # 选择库位（优先满足数量且库存最多的库位），并沿用"库存不足"校验。
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")
        inbound = self._call("POST", "/inbound-orders/", {"supplier": "自动库位测试"})
        self._call("POST", f"/inbound-orders/{inbound['id']}/items",
                   {"goods_barcode": "SAME", "location_code": "S-L1", "quantity": 4})
        self._call("POST", f"/inbound-orders/{inbound['id']}/submit")
        out = self._call("POST", "/outbound-orders/", {"customer": "自动库位测试"})
        # 省略库位：自动带出有库存的库位
        item = self._call("POST", f"/outbound-orders/{out['id']}/items",
                          {"goods_barcode": "SAME", "quantity": 2})
        self.assertEqual(item["location_code"], "S-L1")
        self.assertEqual(item["quantity"], 2.0)
        # 超过该仓总库存：自动选库位后仍按库存不足拒绝
        self._call("POST", f"/outbound-orders/{out['id']}/items",
                   {"goods_barcode": "SAME", "quantity": 999}, expected=400)
        # 显式传库位仍正常工作
        item2 = self._call("POST", f"/outbound-orders/{out['id']}/items",
                           {"goods_barcode": "SAME", "location_code": "S-L1", "quantity": 1})
        self.assertEqual(item2["location_code"], "S-L1")
        self._call("DELETE", f"/outbound-orders/{out['id']}")

    def test_deactivating_warehouse_repairs_current_warehouse(self):
        # 评审第 6 轮 P2：管理员直接停用仓库时，须同步修复"当前仓库指向该仓"的用户，
        # 避免重新登录后仓库列表已过滤停用仓、当前仓库却仍指向它；无启用授权仓库
        # 时清空选中状态（登录时兜底同样生效）。
        wh4 = self._call("POST", "/warehouses/", {"code": "S4", "name": "停用同步测试"})["id"]
        try:
            op_id = self._call("POST", "/users/", {
                "username": "scope-sync", "password": "password2", "full_name": "停用同步用户",
                "role": "operator", "warehouse_ids": [self.wh1],
            })["id"]
            auth = self._login("scope-sync", "password2")["access_token"]
            self._call("POST", f"/users/{op_id}/assign-warehouse?warehouse_id={wh4}")
            self._call("POST", f"/users/{op_id}/switch-warehouse?warehouse_id={wh4}", auth=auth)
            self.assertEqual(self._login("scope-sync", "password2")["user"]["current_warehouse_id"], wh4)
            # 停用 wh4：受影响用户当前仓库立即重指到启用授权仓 wh1（无需重新登录）
            self._call("PUT", f"/warehouses/{wh4}", {"is_active": False})
            rows = self._call("GET", f"/users/{op_id}/warehouses")
            self.assertEqual([r["id"] for r in rows if r["is_current"]], [self.wh1])
            self.assertEqual(self._login("scope-sync", "password2")["user"]["current_warehouse_id"], self.wh1)
            # 前端/服务端状态一致：货物查询正常
            self._call("GET", "/goods/", auth=auth)
            # 只授权停用仓库的用户：当前仓库清空，登录快照不含停用仓（登录兜底修复）
            bare_id = self._call("POST", "/users/", {
                "username": "scope-sync-bare", "password": "password2", "full_name": "停用无备选",
                "role": "operator", "warehouse_ids": [wh4],
            })["id"]
            login = self._login("scope-sync-bare", "password2")
            self.assertIsNone(login["user"]["current_warehouse_id"])
            self.assertEqual(login["user"]["warehouses"], [])
            self._call("DELETE", f"/users/{bare_id}")
            self._call("DELETE", f"/users/{op_id}")
        finally:
            self._call("DELETE", f"/users/{self.admin_id}/unassign-warehouse?warehouse_id={wh4}")
            self._call("PUT", f"/warehouses/{wh4}", {"is_active": False})

    def test_delete_draft_order_after_warehouse_unassigned(self):
        # 评审第 6 轮 P2：删除草稿单同样须校验目标仓库授权——操作员被撤销仓库授权后
        # 不能再删除该仓库下的旧草稿单（此前仅校验 operator_id）。
        op_id = self._call("POST", "/users/", {
            "username": "scope-delop", "password": "password2", "full_name": "删单权限测试",
            "role": "operator", "warehouse_ids": [self.wh1],
        })["id"]
        auth = self._login("scope-delop", "password2")["access_token"]
        inbound = self._call("POST", "/inbound-orders/", {"supplier": "删单测试"}, auth=auth)
        outbound = self._call("POST", "/outbound-orders/", {"customer": "删单测试"}, auth=auth)
        self._call("DELETE", f"/users/{op_id}/unassign-warehouse?warehouse_id={self.wh1}")
        # 撤销授权后删除旧草稿单：403，单据仍在（管理员可见）
        self._call("DELETE", f"/inbound-orders/{inbound['id']}", auth=auth, expected=403)
        self._call("DELETE", f"/outbound-orders/{outbound['id']}", auth=auth, expected=403)
        self.assertEqual(self._call("GET", f"/inbound-orders/{inbound['id']}")["status"], "DRAFT")
        self.assertEqual(self._call("GET", f"/outbound-orders/{outbound['id']}")["status"], "DRAFT")
        # 恢复授权后可删（保留"仅所有人可删"限制）
        self._call("POST", f"/users/{op_id}/assign-warehouse?warehouse_id={self.wh1}")
        self._call("DELETE", f"/inbound-orders/{inbound['id']}", auth=auth)
        self._call("DELETE", f"/outbound-orders/{outbound['id']}", auth=auth)
        self._call("DELETE", f"/users/{op_id}")

    def test_list_scope_error_codes(self):
        # 评审第 7 轮 P2：列表接口的仓库作用域错误必须保留原始状态码——
        # 未选仓 400 / 越权 403 / 停用或不存在 404（此前被接口内的通用 except 改写为 500）。
        nowh_id = self._call("POST", "/users/", {
            "username": "scope-nowh", "password": "password2", "full_name": "无仓库用户",
            "role": "operator", "warehouse_ids": [],
        })["id"]
        nowh = self._login("scope-nowh", "password2")
        self.assertIsNone(nowh["user"]["current_warehouse_id"])
        nowh_auth = nowh["access_token"]
        for path in ("/stock/", "/stock/alerts", "/inbound-orders/", "/outbound-orders/", "/locations/",
                     "/check-orders/", "/inventory/logs"):
            self._call("GET", path, auth=nowh_auth, expected=400)
        # 越权：仓库主管仅授权 wh1，显式查询 wh2 → 403（不是 500）
        for path in ("/stock/", "/stock/alerts", "/inbound-orders/", "/outbound-orders/", "/locations/", "/check-orders/"):
            self._call("GET", f"{path}?warehouse_id={self.wh2}", auth=self.supervisor_auth, expected=403)
        # 不存在的仓库 → 404
        for path in ("/stock/", "/stock/alerts", "/inbound-orders/", "/outbound-orders/", "/locations/", "/check-orders/"):
            self._call("GET", f"{path}?warehouse_id=999999", expected=404)
        # 已停用仓库 → 404
        wh5 = self._call("POST", "/warehouses/", {"code": "S5", "name": "错误码测试"})["id"]
        self._call("PUT", f"/warehouses/{wh5}", {"is_active": False})
        for path in ("/stock/", "/stock/alerts", "/inbound-orders/", "/outbound-orders/", "/locations/", "/check-orders/"):
            self._call("GET", f"{path}?warehouse_id={wh5}", expected=404)
        self._call("DELETE", f"/users/{nowh_id}")


    def test_stock_alerts_follow_live_warehouse_totals(self):
        from core.database import SessionLocal
        from core.models import GoodsStockAlertAudit

        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")
        payload = {"barcode": "ALERT-TEST", "name": "A仓预警", "price": 12}
        goods = self._call("POST", "/goods/", payload)
        goods_path = f"/goods/{goods['id']}"
        self.assertFalse(goods["stock_alert_enabled"])

        def alerts(auth=None):
            data = self._call("GET", "/stock/alerts", auth=auth)
            return [row for row in data["alerts"] if row["barcode"] == payload["barcode"]]

        def scan(kind, quantity, location="S-L1"):
            self._call("POST", "/inventory/scan", {
                "goods_barcode": payload["barcode"], "location_code": location,
                "type": kind, "quantity": quantity,
            })

        self.assertEqual(alerts(), [])
        self._call("PUT", goods_path, {"stock_alert_enabled": True}, expected=422)
        self._call("PUT", goods_path, {"min_stock_quantity": -1}, expected=422)
        self._call("PUT", goods_path, {"stock_alert_enabled": True, "min_stock_quantity": 10},
                   auth=self.viewer_auth, expected=403)
        operator = self._call("POST", "/users/", {"username": "stock-alert-op", "password": "password2",
                              "full_name": "操作员", "role": "operator", "warehouse_ids": [self.wh1]})
        operator_auth = self._login("stock-alert-op", "password2")["access_token"]
        self._call("PUT", goods_path, {"min_stock_quantity": 10}, auth=operator_auth, expected=403)
        self._call("PUT", goods_path, {"stock_alert_enabled": True, "min_stock_quantity": 10},
                   auth=self.supervisor_auth)
        zero = alerts(self.viewer_auth)
        self.assertEqual([(row["quantity"], row["status"]) for row in zero], [(0, "out_of_stock")])
        self.assertNotIn("price", zero[0])

        second = self._call("POST", "/locations/", {
            "warehouse_id": self.wh1, "location_code": "ALERT-L2", "name": "第二库位",
        })
        scan("入库", 3)
        scan("入库", 3, second["location_code"])
        self.assertEqual([(row["quantity"], row["shortage"]) for row in alerts()], [(6, 4)])
        scan("入库", 4)
        self.assertEqual([(row["quantity"], row["status"]) for row in alerts()], [(10, "low")])
        scan("入库", 1)
        self.assertEqual(alerts(), [])
        scan("出库", 1)
        self.assertEqual(alerts()[0]["status"], "low")
        self.assertEqual({row["alert_status"] for row in self._call(
            "GET", "/stock/?goods_barcode=ALERT-TEST&limit=1")}, {"low"})

        scan("入库", 1)
        request = self._call("POST", "/requests/", {
            "applicant_name": "预警测试", "description": "审批扣减", "warehouse_id": self.wh1,
            "items": [{"barcode": payload["barcode"], "quantity": 2}],
        }, expected=201)
        self._call("POST", f"/requests/{request['id']}/status", {"status": "approved"})
        self.assertEqual(alerts()[0]["quantity"], 9)
        order = self._call("POST", "/check-orders/", {"warehouse_id": self.wh1})
        self._call("POST", "/check-orders/items/", {"header_id": order["id"],
                   "goods_barcode": payload["barcode"], "location_code": "S-L1", "check_quantity": 11})
        self._call("POST", f"/check-orders/{order['id']}/complete")
        self.assertEqual(alerts(), [])

        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh2}")
        self._call("POST", "/goods/", {**payload, "name": "B仓预警", "stock_alert_enabled": True,
                                     "min_stock_quantity": 0})
        self.assertEqual([(r["name"], r["status"]) for r in alerts()], [("B仓预警", "out_of_stock")])
        scan("入库", 1, "S-L2")
        self.assertEqual(alerts(), [])
        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")

        with SessionLocal() as db:
            audit = db.query(GoodsStockAlertAudit).filter_by(goods_id=goods["id"]).one()
            self.assertEqual(audit.operator_id, self.supervisor)
            self.assertFalse(json.loads(audit.before_json)["stock_alert_enabled"])
            self.assertEqual(json.loads(audit.after_json)["min_stock_quantity"], 10)

    def test_stock_alert_excel_legacy_and_config_only_updates(self):
        from openpyxl import Workbook

        def upload(columns, rows):
            workbook = Workbook()
            workbook.active.append(["条码", "货物名称", "规格型号", "单位", "单价"] + columns)
            for code, *values in rows:
                workbook.active.append([code, "导入货物", "", "个", 6] + values)
            stream = io.BytesIO()
            workbook.save(stream)
            response = self.client.post("/api/goods/import", files={"file": ("goods.xlsx", stream.getvalue())},
                                        headers={"Authorization": "Bearer " + self.admin["access_token"]})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        self._call("POST", f"/users/{self.admin_id}/switch-warehouse?warehouse_id={self.wh1}")
        goods = self._call("POST", "/goods/", {"barcode": "ALERT-XLS", "name": "保留名称", "price": 9,
                                             "stock_alert_enabled": True, "min_stock_quantity": 10})
        path = f"/goods/{goods['id']}"
        legacy = upload([], [("ALERT-XLS",), ("ALERT-LEGACY",)])
        self.assertEqual((legacy["success_count"], legacy["error_count"]), (1, 1))
        self.assertEqual(self._call("GET", path)["min_stock_quantity"], 10)
        result = upload(["是否预警", "最低库存"], [
            ("ALERT-XLS", "否", None), ("ALERT-NEW", "是", 0),
            ("ALERT-BAD1", "是", None), ("ALERT-BAD2", "否", -1),
            ("ALERT-BAD3", "是", "NaN"), ("ALERT-BAD4", "错误开关", 0),
        ])
        self.assertEqual((result["success_count"], result["error_count"]), (2, 4))
        updated = self._call("GET", path)
        self.assertEqual((updated["name"], updated["price"], updated["min_stock_quantity"]),
                         ("保留名称", 9, 10))
        self.assertFalse(updated["stock_alert_enabled"])
        self.assertFalse(self._call("GET", "/goods/?keyword=ALERT-LEGACY")[0]["stock_alert_enabled"])
        self.assertEqual(self._call("GET", "/goods/?keyword=ALERT-NEW")[0]["min_stock_quantity"], 0)


if __name__ == "__main__":
    unittest.main()
