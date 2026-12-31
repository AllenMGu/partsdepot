#!/usr/bin/env python3
"""Playwright 端到端验证（Chromium）：
1. request.html 申请提交：仓库下拉（必选，v2）→ 添加行 → 行内搜索备件 → 候选/选中行显示可用库存 → 超库存软提示 → 提交
1b. 多行异步搜索竞态（乱序响应不错行）/ 重渲染保留搜索词 / 精确聚焦到该行
2. index.html 登录 → request-admin.html 申请管理：点击申请单 → 详情弹窗（表头信息 + 带表头的货物明细表）
   → 弹窗内通过处理（v2 通过即扣库存，确认文案说明扣减与不可撤销）
3b. v2 通过即扣库存：扣减金额核对 / 状态机（重复通过/驳回拦截）/ 库存不足拦截 / 驳回不动库存 / 无明细仅留痕
4. 归档 Tab 点击归档单 → 只读详情（含申请仓库）
"""
import csv
import os
import sys
import tempfile
import time


def _writable_dir(path):
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".w_probe")
        with open(probe, "w") as f:
            f.write("x")
        os.remove(probe)
        return True
    except OSError:
        return False


_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 浏览器缓存目录：优先环境变量，其次仓库内（CI），再次仓库父目录（本机沙箱布局），最后系统临时目录
_browser_cands = [os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
                  os.path.join(_REPO_ROOT, ".pw_browsers"),
                  os.path.join(os.path.dirname(_REPO_ROOT), ".pw_browsers"),
                  os.path.join(tempfile.gettempdir(), "pw_e2e_browsers")]
_browser_cands = [c for c in _browser_cands if c]

def _has_browser(p):
    try:
        return any(x.startswith("chromium-") for x in os.listdir(p))
    except OSError:
        return False

_pw_browsers = next((c for c in _browser_cands if _has_browser(c)), None) \
    or next((c for c in _browser_cands if _writable_dir(c)), None)
if _pw_browsers:
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = _pw_browsers

# HOME 需要可写（某些沙箱内默认 HOME 只读）；可写则保持原值
if not _writable_dir(os.environ.get("HOME") or "/nonexistent"):
    _home_cands = [os.environ.get("PW_E2E_HOME"),
                   os.path.join(_REPO_ROOT, ".pw_home"),
                   os.path.join(tempfile.gettempdir(), "pw_e2e_home")]
    _home_cands = [c for c in _home_cands if c]
    _pw_home = next((c for c in _home_cands if _writable_dir(c)), None)
    if not _pw_home:
        raise SystemExit("找不到可写的 HOME/PW_E2E_HOME 目录")
    os.environ["HOME"] = _pw_home

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:%s" % os.environ.get("PW_E2E_PORT", "8099")
results = []

def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS" if cond else "FAIL") + " | " + name + ((" | " + str(detail)) if (detail and not cond) else ""))

def wait_js(page, cond_arrow_js, timeout_ms=5000):
    """CSP 安全等待（页面 script-src 无 'unsafe-eval'）：
    Playwright wait_for_function 的轮询会落到页面 RAF/setTimeout 任务上下文，
    其中 globalThis.eval 被 CSP 拦截（实测：同一 eval 在 CDP 同步上下文可用、
    异步上下文被拒）。因此改用逐轮独立 evaluate（每轮都是 CDP 同步上下文）轮询。
    cond_arrow_js 必须是箭头函数表达式字符串，返回 truthy 即视为满足。"""
    deadline = time.time() + timeout_ms / 1000.0
    while True:
        if page.evaluate(cond_arrow_js):
            return
        if time.time() >= deadline:
            raise TimeoutError("wait_js 超时: " + cond_arrow_js)
        page.wait_for_timeout(100)

with sync_playwright() as p:
    browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
    # 浏览器（申请人视角）使用独立 X-Real-IP 分桶（8.8.8.210），与种子脚本（127.0.0.1）、
    # §3b API 侧（8.8.8.201/202）互不干扰——测试即模拟多个不同客户端 IP，
    # 避免同一限流桶（搜索 30 次/分钟）被测试自身撞满导致假 429
    ctx = browser.new_context(viewport={"width": 1280, "height": 900},
                              extra_http_headers={"X-Real-IP": "8.8.8.210"})
    page = ctx.new_page()
    page.set_default_timeout(15000)
    dialogs = []
    page.on("dialog", lambda d: (d.accept(), dialogs.append(d.message)))

    # 诊断（CI 排障 2026-12-31）：记录 /api/requests/ 响应状态，近期列表等待超时时打印现场
    _recent_resp_log = []
    page.on("response", lambda r: _recent_resp_log.append((r.url.split("?")[0], r.status))
            if "/api/requests/" in r.url else None)

    def diag_recent(tag):
        try:
            wh = page.evaluate("() => (document.getElementById('currentWarehouse')||{}).textContent || '?'")
            tbody = page.evaluate("() => (document.getElementById('recentBody')||{}).innerHTML || '?'")
        except Exception as exc:
            wh, tbody = "<eval-err>", str(exc)
        print("DIAG[%s] warehouse=%s resp=%s tbody=%s" % (tag, wh, _recent_resp_log[-6:], tbody[:300]),
              flush=True)

    # ================= 1. 申请提交页 =================
    page.goto(BASE + "/request.html")
    page.wait_for_selector("#addGoodsRowBtn")
    check("提交页：可见『添加货物行』按钮", page.is_visible("#addGoodsRowBtn"))
    # 2026-12-30 业务调整：打开页面默认带一行未选择的货物行（货物必填，减少一次点击）
    check("提交页：初始默认一行未选货物行", page.locator("#goodsTableBody tr").count() == 1
          and page.locator("#goodsSearchResults").evaluate("el => el.classList.contains('hidden')"))
    # 申请仓库下拉（v2 通过即扣库存：提交时必选仓库）——双仓环境（评审 P1：展示仓库=扣减仓库）
    page.wait_for_selector("#warehouseId option:not([value=''])", timeout=5000, state="attached")
    check("提交页：申请仓库下拉已加载并默认选中",
          page.locator("#warehouseId option").count() >= 1 and page.locator("#warehouseId").input_value() != "",
          page.locator("#warehouseId").inner_text())
    check("提交页：仓库下拉含两个仓（一号仓/二号仓），默认一号仓",
          page.locator("#warehouseId option").count() == 2
          and "一号仓" in page.locator("#warehouseId option").nth(0).inner_text()
          and "二号仓" in page.locator("#warehouseId option").nth(1).inner_text(),
          page.locator("#warehouseId").inner_text())

    # ---------- 独立档案：切换仓库必须清除旧仓已选货物与候选 ----------
    page.click("#addGoodsRowBtn")
    page.locator("#goodsTableBody tr:nth-child(1) input[type=text]").fill("密封圈")
    page.locator("#goodsTableBody tr:nth-child(1) button[title=搜索备件]").click()
    page.wait_for_selector("#goodsSearchResults:not(.hidden)")
    first = page.locator("#goodsSearchResults li button").first
    check("仓库联动：一号仓密封圈库存 0", "可用库存 0" in first.inner_text(), first.inner_text())
    first.click()
    check("仓库联动：一号仓已选货物", "测试密封圈" in page.locator("#goodsTableBody").inner_text())
    page.locator("#warehouseId").select_option(index=1)
    check("仓库联动：切仓清除已选货物与候选", page.locator("#goodsTableBody tr").count() == 0
          and page.locator("#goodsSearchResults").evaluate("el => el.classList.contains('hidden')"))
    page.click("#addGoodsRowBtn")
    page.locator("#goodsTableBody tr:nth-child(1) input[type=text]").fill("密封圈")
    page.locator("#goodsTableBody tr:nth-child(1) button[title=搜索备件]").click()
    page.wait_for_selector("#goodsSearchResults:not(.hidden)")
    hit = page.locator("#goodsSearchResults li button").first
    check("仓库联动：二号仓重新搜索库存 100", "可用库存 100" in hit.inner_text(), hit.inner_text())
    hit.click()
    page.locator("#warehouseId").select_option(index=0)
    check("仓库联动：切回一号仓再次清空货物", page.locator("#goodsTableBody tr").count() == 0)

    # 添加第一行
    page.click("#addGoodsRowBtn")
    page.wait_for_selector("#goodsTableBody tr")
    row1_input = page.locator("#goodsTableBody tr:nth-child(1) input[type=text]")
    check("提交页：新行含行内搜索框", row1_input.count() == 1)
    ths = [t.inner_text().replace("*", "").strip() for t in page.locator("table:has(tbody#goodsTableBody) thead th").all()]
    check("提交页：表格有 5 列表头（# / 备件 / 可用库存 / 数量 / 操作）",
          ths == ["#", "备件", "可用库存", "数量", ""], ths)

    # 行内搜索：轴承
    row1_input.fill("轴承")
    page.locator("#goodsTableBody tr:nth-child(1) button[title=搜索备件]").click()
    page.wait_for_selector("#goodsSearchResults:not(.hidden)")
    first_result = page.locator("#goodsSearchResults li button").first
    check("提交页：搜索结果出现且含可用库存",
          "测试轴承" in first_result.inner_text() and "可用库存 12 个" in first_result.inner_text(),
          first_result.inner_text())

    # 选择备件
    first_result.click()
    row1 = page.locator("#goodsTableBody tr:nth-child(1)")
    check("提交页：选中后行内显示备件名", "测试轴承" in row1.inner_text())
    check("提交页：选中后『可用库存』列显示 12 个", "12 个" in row1.locator("td:nth-child(3)").inner_text(),
          row1.locator("td:nth-child(3)").inner_text())

    # 数量 99 → 超库存软提示
    qty1 = row1.locator("input[type=number]")
    qty1.fill("99")
    page.wait_for_selector("#goodsTableBody .qty-warn:not(.hidden)", timeout=3000)
    check("提交页：数量超可用库存 → 出现软提示", "超过可用库存" in row1.inner_text())
    qty1.fill("3")

    # 添加第二行：密封圈（无库存）
    page.click("#addGoodsRowBtn")
    row2 = page.locator("#goodsTableBody tr:nth-child(2)")
    check("提交页：可继续添加第二行", row2.count() == 1)
    row2_input = row2.locator("input[type=text]")
    row2_input.fill("密封圈")
    row2.locator("button[title=搜索备件]").click()
    page.wait_for_selector("#goodsSearchResults:not(.hidden)")
    r2 = page.locator("#goodsSearchResults li button").first
    check("提交页：无库存备件的候选显示『可用库存 0』", "可用库存 0" in r2.inner_text(), r2.inner_text())
    r2.click()
    row2 = page.locator("#goodsTableBody tr:nth-child(2)")
    check("提交页：第二行选中且库存列显示 0（无库存）", "无库存" in row2.locator("td:nth-child(3)").inner_text(),
          row2.locator("td:nth-child(3)").inner_text())
    row2.locator("input[type=number]").fill("2")

    # 填写表单并提交
    page.fill("#applicantName", "浏览器申请人")
    check("提交页：无邮箱输入框", page.locator("#contact").count() == 0)
    check("提交页：部门固定六个选项",
          page.locator("#department option").all_text_contents()[1:] == ['行政事务部', '工程管理部', '安全管理部', '生产技术部', '质量管理', '综合管理部'])
    page.select_option("#department", "行政事务部")
    page.fill("#description", "Playwright 端到端：两行备件")
    page.click("#submitBtn")
    page.wait_for_selector("#successPanel:not(.hidden)")
    ref = page.locator("#refValue").inner_text()
    check("提交页：提交成功并显示申请编号", ref.startswith("APP-"), ref)

    # 未选备件的行不参与提交（添加一行不选，再提交，仍成功）
    page.click("#resetBtn")
    page.click("#addGoodsRowBtn")
    rowx = page.locator("#goodsTableBody tr:nth-child(1) input[type=text]")
    rowx.fill("轴承")
    page.locator("#goodsTableBody tr:nth-child(1) button[title=搜索备件]").click()
    page.wait_for_selector("#goodsSearchResults:not(.hidden)")
    page.locator("#goodsSearchResults li button").first.click()
    page.locator("#goodsTableBody tr:nth-child(1) input[type=number]").fill("4")
    # 第二行保持未选择
    page.click("#addGoodsRowBtn")
    page.fill("#applicantName", "浏览器申请人B")
    page.fill("#description", "一行已选 + 一行未选")
    # 2026-12-30 业务调整：部门必填，提交前需选择
    page.select_option("#department", "工程管理部")
    page.click("#submitBtn")
    page.wait_for_selector("#successPanel:not(.hidden)")
    check("提交页：未选择备件的行不阻断提交（只提交已选行）", True)
    ref2 = page.locator("#refValue").inner_text()
    check("提交页：第二张申请编号不同", ref2 != ref, ref2)
    page.click("#resetBtn")

    # ================= 1b. 审核修复验证：多行异步竞态 / 输入保留 / 精确聚焦 =================
    # 注：resetBtn 位于 successPanel 内（提交成功后才可见），干净状态一律用整页重载获取
    def fresh_page():
        page.goto(BASE + "/request.html")
        page.wait_for_selector("#addGoodsRowBtn")

    # P1：两行搜索交错 → 延迟的过期结果不得被选入错误的行
    fresh_page()
    # 在页面内包装 fetch：把行1（8888001 轴承）的响应人为延迟 1.5s（浏览器端延迟，
    # 不阻塞 Playwright 分发线程，从而得到真实乱序）；真实数据仍由后端返回
    page.evaluate("""
        () => {
            const orig = window.fetch;
            window.fetch = function (url, opts) {
                const u = String(url);
                if (u.indexOf('q=8888001') !== -1) {
                    return new Promise((resolve, reject) =>
                        setTimeout(() => Promise.resolve(orig.call(window, u, opts)).then(resolve, reject), 1500));
                }
                return orig.call(window, u, opts);
            };
        }
    """)

    # 行1 搜索（响应延迟 1.5s）→ 行2 搜索（即时响应）→ 行2 的结果先到
    page.click("#addGoodsRowBtn")
    page.locator("#goodsTableBody tr:nth-child(1) input[type=text]").fill("8888001")
    page.locator("#goodsTableBody tr:nth-child(1) button[title=搜索备件]").click()
    page.click("#addGoodsRowBtn")
    page.locator("#goodsTableBody tr:nth-child(2) input[type=text]").fill("8888002")
    page.locator("#goodsTableBody tr:nth-child(2) button[title=搜索备件]").click()
    page.wait_for_selector("#goodsSearchResults:not(.hidden)")
    first = page.locator("#goodsSearchResults li button").first
    check("竞态：行2（快响应）的结果先展示在候选面板", "测试密封圈" in first.inner_text(), first.inner_text())

    page.wait_for_timeout(2000)  # 行1 的延迟响应此时已返回
    first = page.locator("#goodsSearchResults li button").first
    check("竞态：行1 的迟到过期结果未覆盖当前面板",
          "测试密封圈" in first.inner_text() and "测试轴承" not in first.inner_text(), first.inner_text())

    first.click()
    row1 = page.locator("#goodsTableBody tr:nth-child(1)")
    row2 = page.locator("#goodsTableBody tr:nth-child(2)")
    check("竞态：候选正确归属行2", "测试密封圈" in row2.inner_text(), row2.inner_text())
    check("竞态：行1 未被错误选中", row1.locator("input[type=text]").count() == 1, row1.inner_text())
    check("竞态：行1 的搜索词在重渲染后保留",
          row1.locator("input[type=text]").input_value() == "8888001",
          row1.locator("input[type=text]").input_value())

    # 行1 重新搜索 → 结果归属行1
    page.locator("#goodsTableBody tr:nth-child(1) button[title=搜索备件]").click()
    page.wait_for_selector("#goodsSearchResults:not(.hidden)")
    page.locator("#goodsSearchResults li button").first.click()
    row1 = page.locator("#goodsTableBody tr:nth-child(1)")
    check("竞态：行1 重新搜索后结果归属行1", "测试轴承" in row1.inner_text(), row1.inner_text())
    check("竞态：两行各自选中正确备件",
          "测试轴承" in row1.inner_text() and "测试密封圈" in row2.inner_text())
    fresh_page()

    # P2：重新渲染（添加/删除其他行）不丢失未完成行的搜索词
    page.click("#addGoodsRowBtn")
    page.locator("#goodsTableBody tr:nth-child(1) input[type=text]").fill("轴承")
    page.click("#addGoodsRowBtn")
    check("输入保留：添加新行（触发重渲染）后前一行搜索词仍在",
          page.locator("#goodsTableBody tr:nth-child(1) input[type=text]").input_value() == "轴承")
    page.locator("#goodsTableBody tr:nth-child(1) button[title=搜索备件]").click()
    page.wait_for_selector("#goodsSearchResults:not(.hidden)")
    page.click("#addGoodsRowBtn")
    check("输入保留：结果展示中再添加行，行1 搜索词仍在",
          page.locator("#goodsTableBody tr:nth-child(1) input[type=text]").input_value() == "轴承")
    page.locator("#goodsTableBody tr:nth-child(3) button[title=移除该行]").click()
    check("输入保留：删除其他行后行1 搜索词仍在",
          page.locator("#goodsTableBody tr:nth-child(1) input[type=text]").input_value() == "轴承")
    fresh_page()

    # 聚焦：添加行 / 选中 / 更换 都聚焦到「该行」而非最后一行
    def focused_row_id():
        return page.evaluate(
            "() => { const a = document.activeElement;"
            " const tr = a && a.closest ? a.closest('tr[data-row-id]') : null;"
            " return tr ? tr.dataset.rowId : null; }")

    page.click("#addGoodsRowBtn")
    # 2026-12-30：页面默认带一行货物行，新添加的行是最后一行
    new_row_id = page.evaluate("() => document.querySelector('#goodsTableBody tr:last-child').dataset.rowId")
    check("聚焦：添加行后焦点落在该行输入框", focused_row_id() == new_row_id, str(focused_row_id()))

    page.locator("#goodsTableBody tr:nth-child(1) input[type=text]").fill("轴承")
    page.locator("#goodsTableBody tr:nth-child(1) button[title=搜索备件]").click()
    page.wait_for_selector("#goodsSearchResults:not(.hidden)")
    page.locator("#goodsSearchResults li button").first.click()
    check("聚焦：选中后焦点落在该行数量框",
          focused_row_id() == page.evaluate("() => document.querySelector('#goodsTableBody tr').dataset.rowId"),
          str(focused_row_id()))

    page.click("#addGoodsRowBtn")
    page.locator("#goodsTableBody tr:nth-child(2) input[type=text]").fill("密封圈")
    page.locator("#goodsTableBody tr:nth-child(2) button[title=搜索备件]").click()
    page.wait_for_selector("#goodsSearchResults:not(.hidden)")
    page.locator("#goodsSearchResults li button").first.click()
    row1_id = page.evaluate("() => document.querySelectorAll('#goodsTableBody tr')[0].dataset.rowId")
    page.locator("#goodsTableBody tr:nth-child(1) button:has-text(\"更换\")").click()
    check("聚焦：『更换』后焦点落回该行（行1）搜索框而非最后一行", focused_row_id() == row1_id, str(focused_row_id()))
    fresh_page()

    # ================= 2. 登录 =================
    page.goto(BASE + "/index.html")
    page.fill("#username", "admin")
    page.fill("#password", "Admin-Test-2026")
    page.click("#loginForm button[type=submit], #loginForm [type=submit]")
    page.wait_for_url("**/dashboard*.html", timeout=15000)
    check("登录：跳转仪表盘", "dashboard" in page.url)
    dashboard = page.frame_locator("#spaViewFrame")
    counts = dashboard.locator("#alertCounts", has_text="启用预警 2")
    counts.wait_for()
    check("仪表盘显示本仓启用、低库存和零库存统计", "低库存 1 · 零库存 1" in counts.inner_text())

    # ================= 2b. 评审 P2：管理员升降级后的前端仓库状态（真实 UI 登录） =================
    # 桌面 Web 与 H5 的仓库列表/当前仓库均来自登录响应的 user 快照：
    #   1) 升为管理员后重新登录，快照应含全部启用仓库（此前只有历史分配记录）；
    #   2) 管理员在 B 仓时被降级为操作员（仅授权 A 仓），服务端当前仓库须重指回 A 仓，
    #      重新登录后前端"当前仓库"与服务端一致（不再显示无权限的 B 仓）。
    _whs = page.evaluate("() => (typeof userWarehouses !== 'undefined' ? userWarehouses : []).map(w => ({id: w.id, name: w.name}))")
    _w1 = next((w for w in _whs if w["name"] == "一号仓"), None)
    _w2 = next((w for w in _whs if w["name"] == "二号仓"), None)
    if not (_w1 and _w2):
        check("升降级前端：双仓环境可用", False, str(_whs))
    else:
        # 1) 管理员经 UI 会话建操作员（仅授权一号仓）并升为管理员
        _promo = page.evaluate("""async (w1) => {
            const r = await fetch('/api/users/', {method: 'POST', headers: {'content-type': 'application/json'},
                body: JSON.stringify({username: 'pw-promo', password: 'Promo-Test-2026',
                    full_name: '升降级测试', role: 'operator', warehouse_ids: [w1]})});
            const d = await r.json();
            if (r.status !== 200 && r.status !== 201) return {error: r.status + ' ' + JSON.stringify(d)};
            const r2 = await fetch('/api/users/' + d.id, {method: 'PUT', headers: {'content-type': 'application/json'},
                body: JSON.stringify({role: 'admin'})});
            return {id: d.id, ok: r2.ok};
        }""", _w1["id"])
        if "id" not in _promo:
            check("升降级前端：建号/升级成功", False, str(_promo))
        else:
            pid = _promo["id"]
            try:
                # 2) 独立上下文真实登录已晋升管理员：仓库列表 = 全部启用仓库，并可切到未分配的二号仓
                ctx2 = browser.new_context(viewport={"width": 1280, "height": 900},
                                          extra_http_headers={"X-Real-IP": "8.8.8.211"})
                page2 = ctx2.new_page()
                page2.set_default_timeout(15000)
                page2.goto(BASE + "/index.html")
                page2.fill("#username", "pw-promo")
                page2.fill("#password", "Promo-Test-2026")
                page2.click("#loginForm button[type=submit], #loginForm [type=submit]")
                page2.wait_for_url("**/dashboard*.html", timeout=15000)
                _snap = page2.evaluate("() => (typeof userWarehouses !== 'undefined' ? userWarehouses : []).map(w => w.id)")
                check("升降级前端：晋升后真实登录，仓库快照含全部启用仓库",
                      sorted(_snap) == sorted([_w1["id"], _w2["id"]]), str(_snap))
                page2.click("#warehouseSelector")
                page2.wait_for_selector("#warehouseList div", timeout=5000)
                _names = page2.evaluate("() => Array.from(document.querySelectorAll('#warehouseList div')).map(d => d.innerText)")
                check("升降级前端：下拉同时显示一号仓/二号仓",
                      any("一号仓" in t for t in _names) and any("二号仓" in t for t in _names), str(_names))
                page2.locator("#warehouseList div", has_text="二号仓").first.click()
                wait_js(page2, "() => (document.getElementById('currentWarehouse') || {}).textContent === '二号仓'")
                check("升降级前端：未分配的二号仓切换成功（前端+服务端一致）", True)
                # 3) 用户停留在二号仓时被降级为操作员（仅授权一号仓）：当前仓库重指回一号仓
                _dem = page.evaluate("""async (pid) => {
                    const r = await fetch('/api/users/' + pid, {method: 'PUT', headers: {'content-type': 'application/json'},
                        body: JSON.stringify({role: 'operator'})});
                    return {status: r.status, data: await r.json()};
                }""", pid)
                check("升降级前端：降级接口成功", _dem.get("status") == 200, str(_dem))
                page2.click("#userMenu")
                page2.wait_for_selector("#userDropdown:not(.hidden)", timeout=5000)
                page2.click("#logoutButton")
                page2.wait_for_url("**/index.html", timeout=10000)
                page2.fill("#username", "pw-promo")
                page2.fill("#password", "Promo-Test-2026")
                page2.click("#loginForm button[type=submit], #loginForm [type=submit]")
                page2.wait_for_url("**/dashboard*.html", timeout=15000)
                wait_js(page2, "() => (document.getElementById('currentWarehouse') || {}).textContent === '一号仓'")
                check("升降级前端：降级重登录后当前仓库已重指到授权的一号仓", True)
                _snap2 = page2.evaluate("() => (typeof userWarehouses !== 'undefined' ? userWarehouses : []).map(w => w.id)")
                check("升降级前端：降级后仓库快照回到授权集合", sorted(_snap2) == [_w1["id"]], str(_snap2))
            finally:
                ctx2.close()
                # 4) 清理测试用户
                page.evaluate("""async (pid) => {
                    const r = await fetch('/api/users/' + pid, {method: 'DELETE'});
                    return r.status;
                }""", pid)

    # ================= 2c. 复核问题（2026-11）：切仓自动刷新 + 列表跟随当前仓库 =================
    # 1) 库存页仅显示"当前仓库"数据（此前多仓授权用户会同时看到两个仓库）；
    # 2) 右上角切换仓库后页面数据自动刷新（无需手动刷新浏览器）。
    page.goto(BASE + "/stock.html")
    page.wait_for_selector("#stockTableBody tr")
    wait_js(page, "() => Array.from(document.querySelectorAll('#stockTableBody tr')).some(tr => tr.innerText.includes('8888001'))")
    wait_js(page, "() => document.querySelector('#stockAlertRows').textContent.includes('8888002')")
    check("预警清单包含无库存行的货物", "零库存 1" in page.locator("#stockAlertCounts").text_content())
    page.select_option("#filterAlertStatus", "out_of_stock")
    missing_row = page.locator("#stockTableBody tr", has_text="8888002")
    check("缺货筛选显示从未入库的货物且无库存详情入口",
          missing_row.count() == 1 and "无库存记录" in missing_row.inner_text()
          and missing_row.locator('[data-act="view-stock"]').count() == 0)
    check("无库存记录的最后更新时间显示为破折号", missing_row.locator("td").nth(5).inner_text() == "—")
    with page.expect_download() as download_info:
        page.click("#exportStockBtn")
    missing_export = download_info.value
    if missing_export.suggested_filename.endswith(".xlsx"):
        from openpyxl import load_workbook

        with open(missing_export.path(), "rb") as stream:
            workbook = load_workbook(stream, read_only=True)
            headers, *values = workbook.active.values
            exported_rows = [dict(zip(headers, row)) for row in values]
            workbook.close()
    else:
        with open(missing_export.path(), encoding="utf-8-sig", newline="") as stream:
            exported_rows = list(csv.DictReader(stream))
    check("库存导出中无库存记录的最后更新时间显示为破折号",
          [row["最后更新"] for row in exported_rows if row["货物条码"] == "8888002"] == ["—"])
    page.select_option("#filterLocation", label="A1 - 库位A1")
    check("按库位筛选排除没有库位的缺货货物", missing_row.count() == 0)
    page.select_option("#filterLocation", "")
    page.select_option("#filterAlertStatus", "low")
    check("库存预警筛选只保留低库存", "8888001" in page.locator("#stockTableBody").inner_text()
          and "8888003" not in page.locator("#stockTableBody").inner_text())
    page.select_option("#filterAlertStatus", "")
    _rows_before = page.evaluate("() => Array.from(document.querySelectorAll('#stockTableBody tr')).map(tr => tr.innerText)")
    _data_before = [t for t in _rows_before if "8888" in t]
    check("切仓刷新：库存页初始只显示一号仓数据（含 8888001，不含 8888002）",
          bool(_data_before) and all("8888001" in t or "8888003" in t for t in _data_before)
          and not any("8888002" in t for t in _data_before)
          and all("一号仓" in t for t in _data_before),
          str(_rows_before))
    page.select_option("#filterAlertStatus", "low")
    page.click("#warehouseSelector")
    page.wait_for_selector("#warehouseList div", timeout=5000)
    page.locator("#warehouseList div", has_text="二号仓").first.click()
    wait_js(page, "() => Array.from(document.querySelectorAll('#stockTableBody tr')).some(tr => tr.innerText.includes('8888002'))")
    wait_js(page, "() => document.querySelector('#stockAlertCounts').textContent.includes('启用预警 0')")
    check("切仓清空预警筛选和清单", page.locator("#filterAlertStatus").input_value() == ""
          and page.locator("#stockAlertRows").text_content().strip() == "")
    _rows_after = page.evaluate("() => Array.from(document.querySelectorAll('#stockTableBody tr')).map(tr => tr.innerText)")
    _data_after = [t for t in _rows_after if "8888" in t]
    check("切仓刷新：切换后库存页自动刷新为二号仓数据（含 8888002，不含 8888001）",
          bool(_data_after) and any("8888002" in t for t in _data_after)
          and not any("8888001" in t for t in _data_after)
          and all("二号仓" in t for t in _data_after),
          str(_rows_after))
    check("切仓刷新：数据刷新未触发整页跳转（仍停留在库存页）", page.url.rstrip("/").endswith("/stock.html"), page.url)
    # 切回一号仓（环境复原），并确认刷新回一号仓数据
    page.click("#warehouseSelector")
    page.wait_for_selector("#warehouseList div", timeout=5000)
    page.locator("#warehouseList div", has_text="一号仓").first.click()
    wait_js(page, "() => Array.from(document.querySelectorAll('#stockTableBody tr')).some(tr => tr.innerText.includes('8888001'))")

    # ================= 2d. 评审第 7 轮 P1：扫码页切仓必须清空旧货物 =================
    # 两个仓库存在相同条码但不同货物时，切仓后旧扫描结果不能残留，否则可能按新仓
    # 条码误提交。这里在二号仓补一个与一号仓同条码的货物，验证切仓即清空。
    _dup = page.evaluate("""async (arg) => {
        // 种子数据两仓都有 8888001（同名"测试轴承"）；临时把二号仓的档案改名，
        // 以构造"同条码、不同货物"的扫码场景（完成后恢复原名）。
        const sw = async (w) => { await fetch('/api/users/' + arg.uid + '/switch-warehouse?warehouse_id=' + w, {method:'POST'}); };
        await sw(arg.w2);
        const rows = await (await fetch('/api/goods/')).json();
        const g = (rows || []).find(x => x.barcode === '8888001');
        if (!g) { await sw(arg.w1); return {status: 0, id: null}; }
        const r = await fetch('/api/goods/' + g.id, {method:'PUT', headers:{'content-type':'application/json'},
            body: JSON.stringify({name: '二号仓-测试轴承'})});
        const d = await r.json();
        await sw(arg.w1);
        return {status: r.status, id: g.id, name: d.name};
    }""", {"w1": _w1["id"], "w2": _w2["id"],
           "uid": page.evaluate("() => (typeof currentUser !== 'undefined' && currentUser ? currentUser.id : null)")})
    check("扫码切仓：改造二号仓同条码货物名称（8888001）", _dup.get("status") == 200 and bool(_dup.get("id")), str(_dup))
    if _dup.get("id"):
        try:
            page.goto(BASE + "/scan.html")
            page.wait_for_selector("#manualInputBtn")
            page.click("#manualInputBtn")
            page.fill("#manualGoodsBarcode", "8888001")
            page.fill("#manualLocationCode", "A1")
            page.click("#manualSubmitBtn")
            wait_js(page, "() => (document.getElementById('goodsName')||{}).value === '测试轴承'")
            check("扫码切仓：一号仓扫同条码显示一号仓货物", True)
            # 切到二号仓：旧货物名称/扫描结果/提交按钮必须全部清空
            page.click("#warehouseSelector")
            page.wait_for_selector("#warehouseList div", timeout=5000)
            page.locator("#warehouseList div", has_text="二号仓").first.click()
            wait_js(page, "() => (document.getElementById('goodsName')||{}).value === '' && (document.getElementById('submitBtn')||{}).disabled === true")
            _scan_cleared = page.evaluate("""() => ({
                name: (document.getElementById('goodsName')||{}).value || '',
                resultHidden: (document.getElementById('scanResult')||{}).classList.contains('hidden'),
                submitDisabled: (document.getElementById('submitBtn')||{}).disabled === true
            })""")
            check("扫码切仓：切到二号仓后旧货物名称/扫描结果/提交状态已清空",
                  _scan_cleared["name"] == "" and _scan_cleared["resultHidden"] and _scan_cleared["submitDisabled"],
                  str(_scan_cleared))
            # 在二号仓重新扫描同条码 → 显示二号仓货物（数据确实按仓隔离）
            page.fill("#manualGoodsBarcode", "8888001")
            page.fill("#manualLocationCode", "A2")
            page.click("#manualSubmitBtn")
            wait_js(page, "() => (document.getElementById('goodsName')||{}).value === '二号仓-测试轴承'")
            check("扫码切仓：二号仓重新扫描同条码显示二号仓货物", True)
            page.click("#warehouseSelector")
            page.wait_for_selector("#warehouseList div", timeout=5000)
            page.locator("#warehouseList div", has_text="一号仓").first.click()
            wait_js(page, "() => (document.getElementById('goodsName')||{}).value === ''")
        finally:
            _del = page.evaluate("""async (arg) => {
                // 恢复二号仓档案原名（改名前需切到目标仓库，完成后切回一号仓）
                const sw = async (w) => { await fetch('/api/users/' + arg.uid + '/switch-warehouse?warehouse_id=' + w, {method:'POST'}); };
                await sw(arg.w2);
                const r = await fetch('/api/goods/' + arg.id, {method:'PUT', headers:{'content-type':'application/json'},
                    body: JSON.stringify({name: '测试轴承'})});
                await sw(arg.w1);
                return r.status;
            }""", {"w1": _w1["id"], "w2": _w2["id"], "id": _dup["id"],
                   "uid": page.evaluate("() => (typeof currentUser !== 'undefined' && currentUser ? currentUser.id : null)")})
            check("扫码切仓：恢复二号仓货物原名", _del == 200, str(_del))

    # ================= 2e. 评审第 7 轮 P2：筛选竞态与连续切仓 =================
    page.goto(BASE + "/stock.html")
    page.wait_for_selector("#stockTableBody tr")
    wait_js(page, "() => Array.from(document.querySelectorAll('#stockTableBody tr')).some(tr => tr.innerText.includes('8888001'))")
    _sel = page.evaluate("""() => {
        const fw = document.getElementById('filterWarehouse');
        const fl = document.getElementById('filterLocation');
        return {fw: fw ? fw.options.length : 0, fl: fl ? fl.options.length : 0};
    }""")
    page.select_option("#filterWarehouse", index=1)
    if _sel["fl"] > 1:
        page.select_option("#filterLocation", index=1)
    page.click("#warehouseSelector")
    page.wait_for_selector("#warehouseList div", timeout=5000)
    page.locator("#warehouseList div", has_text="二号仓").first.click()
    wait_js(page, "() => Array.from(document.querySelectorAll('#stockTableBody tr')).some(tr => tr.innerText.includes('8888002'))")
    _data_after_filter = page.evaluate("() => Array.from(document.querySelectorAll('#stockTableBody tr')).map(tr => tr.innerText).filter(t => t.includes('8888'))")
    check("切仓竞态：带筛选条件切仓后仍显示新仓数据（不被旧筛选过滤为空）",
          bool(_data_after_filter) and any("8888002" in t for t in _data_after_filter),
          str(_data_after_filter))
    # 快速连续切换 A→B→A：最终必须停留在一号仓且列表为一号仓数据
    page.evaluate("""(ids) => {
        window.switchWarehouse(ids.w1);
        window.switchWarehouse(ids.w2);
        window.switchWarehouse(ids.w1);
    }""", {"w1": _w1["id"], "w2": _w2["id"]})
    wait_js(page, "() => (document.getElementById('currentWarehouse')||{}).textContent === '一号仓'", timeout_ms=20000)
    wait_js(page, "() => Array.from(document.querySelectorAll('#stockTableBody tr')).some(tr => tr.innerText.includes('8888001'))")
    _data_final = page.evaluate("() => Array.from(document.querySelectorAll('#stockTableBody tr')).map(tr => tr.innerText).filter(t => t.includes('8888'))")
    check("切仓竞态：快速 A→B→A 后最终停留一号仓且无旧仓数据覆盖",
          bool(_data_final) and any("8888001" in t for t in _data_final)
          and not any("8888002" in t for t in _data_final)
          and all("一号仓" in t for t in _data_final),
          str(_data_final))

    # 切仓刷新不整页重载：盘点/申请管理/入库单/出库单页面保留页面内状态
    for _path in ("/check.html", "/request-admin.html", "/inbound.html", "/outbound.html"):
        page.goto(BASE + _path)
        page.wait_for_timeout(500)
        page.evaluate("() => { window.__switchMarker = 'kept'; }")
        page.click("#warehouseSelector")
        page.wait_for_selector("#warehouseList div", timeout=5000)
        page.locator("#warehouseList div", has_text="二号仓").first.click()
        wait_js(page, "() => (document.getElementById('currentWarehouse')||{}).textContent === '二号仓'", timeout_ms=20000)
        page.wait_for_timeout(800)
        _kept = page.evaluate("() => window.__switchMarker === 'kept'")
        check("切仓刷新：%s 切仓后未整页重载（保留页面内状态）" % _path, _kept)
        page.click("#warehouseSelector")
        page.wait_for_selector("#warehouseList div", timeout=5000)
        page.locator("#warehouseList div", has_text="一号仓").first.click()
        wait_js(page, "() => (document.getElementById('currentWarehouse')||{}).textContent === '一号仓'", timeout_ms=20000)

    # ================= 2f. 评审第 8 轮 P2：申请管理切仓关闭旧详情弹窗 =================
    _w1_name = _w1.get("name") or "一号仓"
    _w2_name = _w2.get("name") or "二号仓"
    _pending = page.evaluate("""async (arg) => {
        const r = await fetch('/api/requests/', {method:'POST', headers:{'content-type':'application/json'},
            body: JSON.stringify({applicant_name:'切仓详情测试', department:'质量管理', description:'切仓详情测试',
                warehouse_id: arg.w2, items:[{barcode:'8888002', quantity:1}]})});
        return r.status;
    }""", {"w2": _w2["id"]})
    check("申请管理：创建二号仓待处理申请", _pending == 201, str(_pending))
    page.goto(BASE + "/request-admin.html")
    page.wait_for_selector("#recentBody tr")
    # 2026-12：申请列表按当前仓库隔离，二号仓的单子必须切到二号仓才能看到
    page.click("#warehouseSelector")
    page.wait_for_selector("#warehouseList div", timeout=5000)
    page.locator("#warehouseList div", has_text=_w2_name).first.click()
    wait_js(page, "() => (document.getElementById('currentWarehouse')||{}).textContent === " + repr(_w2_name), timeout_ms=20000)
    page.wait_for_function("() => !!document.querySelector('#recentBody button[data-act=\"detail\"]')", timeout=15000)
    page.evaluate("() => { window.__switchMarker2 = 'kept'; }")
    _opened = page.evaluate("""() => {
        const btn = document.querySelector('#recentBody button[data-act="detail"]');
        if (!btn) return false;
        btn.click();
        return true;
    }""")
    if _opened:
        page.wait_for_selector("#detailModal:not(.hidden)", timeout=5000)
        check("申请管理：详情弹窗已打开", True)
        page.click("#warehouseSelector")
        page.wait_for_selector("#warehouseList div", timeout=5000)
        page.locator("#warehouseList div", has_text=_w1_name).first.click()
        wait_js(page, "() => (document.getElementById('currentWarehouse')||{}).textContent === " + repr(_w1_name), timeout_ms=20000)
        page.wait_for_timeout(600)
        _det_closed = page.evaluate("() => document.getElementById('detailModal').classList.contains('hidden') && window.__switchMarker2 === 'kept'")
        check("申请管理：切仓后旧详情弹窗自动关闭且未整页重载", _det_closed)
    else:
        check("申请管理：详情按钮可用", False)

    # ================= 2g. 评审第 9 轮 P1：盘点页货物缓存按仓库隔离 =================
    # 两仓同条码不同货物时，切仓后缓存不能复用旧仓档案（此前 goodsCache 仅按条码缓存）。
    _chk_dup = page.evaluate("""async (arg) => {
        const sw = async (w) => { await fetch('/api/users/' + arg.uid + '/switch-warehouse?warehouse_id=' + w, {method:'POST'}); };
        const mk = async (w) => {
            const r = await fetch('/api/check-orders/', {method:'POST', headers:{'content-type':'application/json'},
                body: JSON.stringify({warehouse_id: w})});
            const d = await r.json();
            return d.id;
        };
        await sw(arg.w2);
        const rows = await (await fetch('/api/goods/')).json();
        const g = (rows || []).find(x => x.barcode === '8888001');
        if (!g) { await sw(arg.w1); return {status: 0, id: null}; }
        const r = await fetch('/api/goods/' + g.id, {method:'PUT', headers:{'content-type':'application/json'},
            body: JSON.stringify({name: '二号仓-盘点轴承'})});
        // 两个仓库各建一张盘点单（打开详情后操作区才可见）
        const w2_order = await mk(arg.w2);
        await sw(arg.w1);
        const w1_order = await mk(arg.w1);
        return {status: r.status, id: g.id, w1Order: w1_order, w2Order: w2_order};
    }""", {"w1": _w1["id"], "w2": _w2["id"],
           "uid": page.evaluate("() => (typeof currentUser !== 'undefined' && currentUser ? currentUser.id : null)")})
    check("盘点页缓存：改造二号仓同条码货物名称并各建盘点单",
          _chk_dup.get("status") == 200 and bool(_chk_dup.get("id")) and bool(_chk_dup.get("w1Order")), str(_chk_dup))
    if _chk_dup.get("id"):
        try:
            page.goto(BASE + "/check.html")
            wait_js(page, "() => (document.getElementById('currentWarehouse')||{}).textContent === " + repr(_w1_name), timeout_ms=15000)
            page.wait_for_selector("#checkOrdersTableBody tr", timeout=15000)
            page.locator("#checkOrdersTableBody button:has-text('查看')").first.click()
            page.wait_for_selector("#checkOperationSection:not(.hidden)", timeout=5000)
            page.fill("#goodsBarcode", "8888001")
            wait_js(page, "() => (document.getElementById('goodsName')||{}).textContent === '测试轴承'")
            check("盘点页缓存：一号仓扫描同条码显示一号仓货物", True)
            # 切到二号仓：盘点详情关闭、旧货物信息隐藏、输入清空（缓存必须清空）
            page.click("#warehouseSelector")
            page.wait_for_selector("#warehouseList div", timeout=5000)
            page.locator("#warehouseList div", has_text=_w2_name).first.click()
            wait_js(page, "() => (document.getElementById('currentWarehouse')||{}).textContent === " + repr(_w2_name), timeout_ms=20000)
            page.wait_for_timeout(600)
            _cache_cleared = page.evaluate("""() => ({
                hidden: document.getElementById('goodsInfo').classList.contains('hidden'),
                barcode: (document.getElementById('goodsBarcode')||{}).value || '',
                sectionHidden: document.getElementById('checkOperationSection').classList.contains('hidden')
            })""")
            check("盘点页缓存：切仓后旧货物信息隐藏、输入清空、详情关闭",
                  _cache_cleared["hidden"] and _cache_cleared["barcode"] == "" and _cache_cleared["sectionHidden"],
                  str(_cache_cleared))
            # 打开二号仓盘点单后再次输入同条码：必须显示二号仓货物（缓存未跨仓复用）
            page.evaluate("() => loadCheckOrders(1)")
            page.wait_for_timeout(800)
            page.locator("#checkOrdersTableBody button:has-text('查看')").first.click()
            page.wait_for_selector("#checkOperationSection:not(.hidden)", timeout=5000)
            page.fill("#goodsBarcode", "8888001")
            wait_js(page, "() => (document.getElementById('goodsName')||{}).textContent === '二号仓-盘点轴承'")
            check("盘点页缓存：二号仓扫描同条码显示二号仓货物（缓存未跨仓复用）", True)
        finally:
            _chk_restore = page.evaluate("""async (arg) => {
                const sw = async (w) => { await fetch('/api/users/' + arg.uid + '/switch-warehouse?warehouse_id=' + w, {method:'POST'}); };
                await sw(arg.w2);
                const r = await fetch('/api/goods/' + arg.id, {method:'PUT', headers:{'content-type':'application/json'},
                    body: JSON.stringify({name: '测试轴承'})});
                await sw(arg.w1);
                return r.status;
            }""", {"w1": _w1["id"], "w2": _w2["id"], "id": _chk_dup["id"],
                   "uid": page.evaluate("() => (typeof currentUser !== 'undefined' && currentUser ? currentUser.id : null)")})
            check("盘点页缓存：恢复二号仓货物原名", _chk_restore == 200, str(_chk_restore))
            # 页面存储仍停在二号仓（UI 切过），切回一号仓保持前后端一致
            try:
                page.click("#warehouseSelector")
                page.wait_for_selector("#warehouseList div", timeout=5000)
                page.locator("#warehouseList div", has_text=_w1_name).first.click()
                wait_js(page, "() => (document.getElementById('currentWarehouse')||{}).textContent === " + repr(_w1_name), timeout_ms=20000)
            except Exception as e:
                check("盘点页缓存：切回一号仓", False, str(e))

    # ================= 3. 申请管理：近期列表 + 详情弹窗 =================
    page.goto(BASE + "/request-admin.html")
    page.wait_for_selector("#recentBody tr")
    rows = page.locator("#recentBody tr")
    check("管理页：近期列表渲染出行", rows.count() >= 2)

    # 找第一张种子申请单（编号 -0001：两行备件）
    target = None
    for i in range(1, rows.count() + 1):
        tr = page.locator(f"#recentBody tr:nth-child({i})")
        if "-0001" in tr.inner_text():
            target = tr
            break
    check("管理页：列表含第一张种子申请单（-0001）", target is not None)
    if target:
        check("管理页：列表行显示申请仓库（一号仓）", "一号仓" in target.inner_text(), target.inner_text())
        refno = [t for t in target.inner_text().split() if t.startswith("APP-")][0]
        # 行内点击打开详情
        target.click()
        page.wait_for_selector("#detailModal:not(.hidden)")
        check("详情弹窗：打开成功", page.is_visible("#detailModal"))
        check("详情弹窗：显示申请编号", refno in page.locator("#detailRef").inner_text())
        check("详情弹窗：显示申请人/邮箱/状态",
              "浏览器测试" in page.locator("#detailInfo").inner_text()
              and "bw@test.com" in page.locator("#detailInfo").inner_text()
              and "待处理" in page.locator("#detailStatus").inner_text(),
              page.locator("#detailInfo").inner_text())
        check("详情弹窗：显示申请仓库（一号仓）",
              "申请仓库" in page.locator("#detailInfo").inner_text()
              and "一号仓" in page.locator("#detailInfo").inner_text(),
              page.locator("#detailInfo").inner_text())
        check("详情弹窗：事由描述完整显示", "Playwright 端到端验证" in page.locator("#detailDescription").inner_text(),
              page.locator("#detailDescription").inner_text())
        # 货物明细表：表头 + 两行
        thead = [t.inner_text().strip() for t in page.locator("table:has(tbody#detailItemsBody) thead th").all()]
        check("详情弹窗：明细表带表头（序号/货物名称/条码/规格型号/单位/数量）",
              all(h in thead for h in ["序号", "货物名称", "条码", "规格型号", "单位", "数量"]), thead)
        items = page.locator("#detailItemsBody tr")
        check("详情弹窗：明细 2 行", items.count() == 2, items.count())
        check("详情弹窗：明细含 测试轴承 x3 与 测试垫片 x2",
              "测试轴承" in items.nth(0).inner_text() and "3 个" in items.nth(0).inner_text()
              and "测试垫片" in items.nth(1).inner_text() and "2 片" in items.nth(1).inner_text(),
              items.nth(0).inner_text() + " || " + items.nth(1).inner_text())
        check("详情弹窗：待处理单显示通过/驳回按钮",
              page.is_visible("#detailApproveBtn") and page.is_visible("#detailRejectBtn"))

        # P2 回归：编辑已有明细时，原货物必须保持选中，允许只改数量后直接保存。
        items.nth(0).locator("button[data-item-action=edit]").click()
        page.fill("#detailItemQty", "4")
        page.click("#detailItemSaveBtn")
        wait_js(page, "document.querySelector('#detailItemsBody tr').innerText.includes('4 个')")
        check("详情弹窗：已有货物只改数量可直接保存（3→4）",
              "4 个" in page.locator("#detailItemsBody tr").first.inner_text(),
              page.locator("#detailItemsBody tr").first.inner_text())
        page.locator("#detailItemsBody tr").first.locator("button[data-item-action=edit]").click()
        page.fill("#detailItemQty", "3")
        page.click("#detailItemSaveBtn")
        wait_js(page, "document.querySelector('#detailItemsBody tr').innerText.includes('3 个')")
        check("详情弹窗：数量恢复为原值，后续审批基线不变",
              "3 个" in page.locator("#detailItemsBody tr").first.inner_text(),
              page.locator("#detailItemsBody tr").first.inner_text())

        # P2 回归：选择原申请中没有的新货物时，详情内立即按新条码查询库存。
        _new_goods_stock_urls = []
        def _capture_new_goods_stock(request):
            if "/api/stock/" in request.url:
                _new_goods_stock_urls.append(request.url)
        page.on("request", _capture_new_goods_stock)
        page.click("#detailAddItemBtn")
        page.fill("#detailGoodsKw", "8888002")
        page.wait_for_selector("#detailGoodsResults button")
        page.locator("#detailGoodsResults button").first.click()
        wait_js(page, "() => Array.from(document.querySelectorAll('#detailSelectedGoods')).some(el => el.innerText.includes('8888002'))")
        page.wait_for_timeout(300)
        check("详情弹窗：新货物选择后立即查询对应条码库存",
              any("goods_barcode=8888002" in url for url in _new_goods_stock_urls),
              _new_goods_stock_urls)
        page.click("#detailItemCancelBtn")
        page.remove_listener("request", _capture_new_goods_stock)

        # 弹窗内通过处理（v2：通过后扣减库存）
        page.click("#detailApproveBtn")
        page.wait_for_selector("#detailModal", state="hidden", timeout=5000)
        check("详情弹窗：处理后自动关闭", page.locator("#detailModal").evaluate("el => el.classList.contains('hidden')"))
        check("详情弹窗：通过确认对话框说明将扣减库存且不可撤销",
              len(dialogs) >= 1 and "扣减" in dialogs[-1] and "不可" in dialogs[-1], dialogs)
        # 列表状态更新
        try:
            wait_js(page,
                    "Array.from(document.querySelectorAll('#recentBody tr')).some(tr => tr.innerText.includes('已通过'))")
        except Exception:
            diag_recent("794-处理后列表")
            raise
        check("管理页：处理后列表状态更新为『已通过』", True)

    # ================= 3b. 通过即扣库存（v2）：扣减金额 / 状态机 / 不足拦截 / 驳回不动库存 =================
    # Playwright 的上下文级 extra_http_headers 会覆盖 fetch 的逐请求头（实测），
    # 故进入 API 侧断言前清空上下文头，让下方逐请求的 X-Real-IP 别名（.201/.202）真正生效
    ctx.set_extra_http_headers({})
    # X-Real-IP 别名：API 侧的搜索/提交与浏览器页面流（8.8.8.210）的限流分桶，避免 E2E 撞 429
    def api_call(method, path, body=None):
        return page.evaluate("""async ([m, u, b]) => {
            const resp = await fetch(u, {
                method: m,
                headers: Object.assign({'X-Real-IP': '8.8.8.201'}, b ? {'Content-Type': 'application/json'} : {}),
                body: b ? JSON.stringify(b) : undefined,
                credentials: 'include'
            });
            let data = null;
            try { data = await resp.json(); } catch (e) {}
            return { status: resp.status, data: data };
        }""", [method, path, body])

    def stock_of(barcode, wh=None):
        return page.evaluate("""async ([q, wh]) => {
            let url = 'api/public/goods-search?q=' + encodeURIComponent(q);
            if (wh) url += '&warehouse_id=' + encodeURIComponent(wh);
            const resp = await fetch(url, { credentials: 'include', headers: {'X-Real-IP': '8.8.8.202'} });
            if (!resp.ok) throw new Error('stock 查询失败: HTTP_' + resp.status + '（' + url + '）');
            const data = await resp.json().catch(() => null);
            if (!data) return null;
            const hit = data.find(g => g.barcode === q);
            return hit ? hit.available_stock : null;
        }""", [barcode, wh])

    wh_list = page.evaluate("""async () => {
        const resp = await fetch('api/public/warehouses', {
            credentials: 'include', headers: {'X-Real-IP': '8.8.8.202'}
        });
        return await resp.json().catch(() => null);
    }""") or []
    whid = wh_list[0]["id"] if wh_list else None
    whid2 = wh_list[1]["id"] if len(wh_list) > 1 else None
    check("仓库接口：public/warehouses 返回两仓（一号仓+二号仓）",
          whid is not None and whid2 is not None and len(wh_list) == 2, wh_list)

    # 取 -0001 申请单 id（用于重复处理验证）
    rid = page.evaluate("""() => {
        const trs = Array.from(document.querySelectorAll('#recentBody tr'));
        const t = trs.find(tr => tr.innerText.includes('-0001'));
        if (!t) return null;
        const btn = t.querySelector('button[data-act]');
        return btn ? parseInt(btn.dataset.id, 10) : null;
    }""")
    check("扣库存：取到 -0001 申请单 id", rid is not None, rid)

    # 通过后的库存变化（按仓库断言，评审 P1）：一号仓 轴承 12→9（扣 3）、垫片 5→2（归档单已扣 1 + 本单扣 2）；二号仓不受影响
    _v = stock_of("8888001", whid)
    check("扣库存：一号仓 轴承 12→9（通过扣减 3）", _v == 9.0, _v)
    _v = stock_of("8888003", whid)
    check("扣库存：一号仓 垫片 5→2（归档单扣 1 + 本单扣 2）", _v == 2.0, _v)
    _v = stock_of("8888002", whid2)
    check("扣库存：二号仓 密封圈不受影响（仍 100）", _v == 100.0, _v)

    # 重复通过 → 状态机拦截（409），库存不变
    if rid is not None:
        ra = api_call("POST", "api/requests/%d/status" % rid, {"status": "approved"})
        check("状态机：重复通过被拦截（409）", ra["status"] == 409, ra)
        check("状态机：拦截信息说明已处理",
              ra["data"] is not None and "已处理" in str(ra["data"].get("detail", "")), ra)
        _v = stock_of("8888001", whid)
        check("扣库存：重复通过失败后库存不变（一号仓轴承仍 9）", _v == 9.0, _v)

    # ---------- 出库单（产品需求：申请确认后出库，必须有出库单） ----------
    # -0001 通过（轴承 x3 + 垫片 x2 @一号仓）应生成一张 COMPLETED 出库单（出库单模块可见）
    ob_list = api_call("GET", "api/outbound-orders/")
    check("出库单：出库单列表可访问且非空",
          ob_list["status"] == 200 and isinstance(ob_list["data"], list) and len(ob_list["data"]) >= 1,
          ob_list["status"])
    ob = next((o for o in (ob_list["data"] or [])
               if isinstance(o, dict) and o.get("customer") == "浏览器测试" and o.get("status") == "COMPLETED"), None)
    check("出库单：-0001 生成出库单（COMPLETED / 客户=浏览器测试 / 一号仓）",
          ob is not None and ob.get("warehouse_name") == "一号仓", ob)
    if ob is not None:
        obd = api_call("GET", "api/outbound-orders/%s" % ob["id"])
        ob_items = (obd["data"] or {}).get("items") or []
        check("出库单：明细=轴承 3 + 垫片 2（与实际扣减一致）",
              obd["status"] == 200 and len(ob_items) == 2
              and any("轴承" in (i.get("goods_name") or "") and abs(i.get("quantity", 0) - 3) < 1e-6 for i in ob_items)
              and any("垫片" in (i.get("goods_name") or "") and abs(i.get("quantity", 0) - 2) < 1e-6 for i in ob_items),
              ob_items)
        check("出库单：总金额 = 3x10 + 2x8 = 46",
              abs(((obd["data"] or {}).get("total_amount") or 0) - 46) < 1e-6, obd["data"])
        # 管理页详情弹窗：出库单号展示
        for i in range(1, 12):
            tr = page.locator("#recentBody tr:nth-child(%d)" % i)
            if "-0001" in tr.inner_text():
                tr.click()
                break
        page.wait_for_selector("#detailModal:not(.hidden)")
        _info = page.locator("#detailInfo").inner_text()
        check("出库单：详情弹窗显示出库单号", "出库单" in _info and ob["order_no"] in _info, _info)
        check("出库单：弹窗提示出库单模块可查", "出库单模块可查" in _info, _info)
        page.keyboard.press("Escape")
        page.wait_for_selector("#detailModal", state="hidden")

    # ---------- 仪表盘：本月入库/出库量应为实际数量合计（反馈 2026-11） ----------
    page.goto(BASE + "/dashboard-view.html")
    page.wait_for_selector("#monthlyOutbound", timeout=15000)
    page.wait_for_timeout(1500)
    _ui_in = page.locator("#monthlyInbound").inner_text().replace(",", "").strip()
    _ui_out = page.locator("#monthlyOutbound").inner_text().replace(",", "").strip()
    _month = time.strftime("%Y-%m")
    _cur = page.evaluate("() => (typeof currentWarehouseId !== 'undefined' ? currentWarehouseId : null)")

    def _sum_qty(rows):
        return sum(float(o.get("total_quantity") or 0) for o in (rows or [])
                   if str(o.get("warehouse_id")) == str(_cur) and str(o.get("create_time", ""))[:7] == _month)

    _exp_in = _sum_qty((api_call("GET", "api/inbound-orders/")["data"] or []))
    _exp_out = _sum_qty((api_call("GET", "api/outbound-orders/")["data"] or []))
    check("仪表盘：本月入库量 = 明细数量合计", abs(float(_ui_in) - _exp_in) < 1e-6, f"ui={_ui_in} exp={_exp_in}")
    check("仪表盘：本月出库量 = 明细数量合计", abs(float(_ui_out) - _exp_out) < 1e-6, f"ui={_ui_out} exp={_exp_out}")

    # ---------- 出库单：库位按库存自动带出（反馈 2026-11） ----------
    # 草稿出库单打开"添加明细"，输入条码后库位应自动带出（不再要求手选），并显示该库位库存。
    _draft_id = page.evaluate("""async () => {
        const r = await fetch('/api/outbound-orders/', {method:'POST', headers:{'content-type':'application/json'},
            body: JSON.stringify({customer:'自动库位E2E'})});
        const d = await r.json();
        return d.id || null;
    }""")
    check("出库单自动库位：创建草稿单", bool(_draft_id), _draft_id)
    if _draft_id:
        try:
            page.goto(BASE + "/outbound.html?orderId=" + str(_draft_id))
            page.wait_for_selector('#orderDetailActions button[data-act="add-item"]', timeout=15000)
            page.click('#orderDetailActions button[data-act="add-item"]')
            page.wait_for_selector("#addItemModal:not(.hidden)", timeout=5000)
            page.fill("#goodsBarcode", "8888001")
            wait_js(page, "() => (document.getElementById('locationCode')||{}).value === 'A1'", timeout_ms=10000)
            _auto = page.evaluate("""() => ({
                loc: (document.getElementById('locationCode')||{}).value || '',
                hint: (document.getElementById('locationStockHint')||{}).textContent || ''
            })""")
            check("出库单自动库位：输入条码后按库存自动带出库位（A1）", _auto["loc"] == "A1", str(_auto))
            check("出库单自动库位：显示当前库位可用库存", "可用库存" in _auto["hint"], str(_auto))
        finally:
            page.evaluate("""async (id) => { await fetch('/api/outbound-orders/' + id, {method:'DELETE'}); }""", _draft_id)

    # ---------- 盘点单作废：删除后保留单号、列表与详情均隐藏（复核 2026-12 P2） ----------
    _ck_a = api_call("POST", "api/check-orders/", {"warehouse_id": whid})
    check("盘点作废：创建盘点单 A", _ck_a["status"] in (200, 201), _ck_a)
    if _ck_a["status"] in (200, 201):
        _ck_a_id = _ck_a["data"]["id"]
        _ck_a_no = _ck_a["data"]["order_no"]
        _ck_del = api_call("DELETE", "api/check-orders/%d" % _ck_a_id)
        check("盘点作废：删除成功（200）", _ck_del["status"] == 200, _ck_del)
        _ck_list = api_call("GET", "api/check-orders/?warehouse_id=%d" % whid)
        check("盘点作废：列表接口返回 200", _ck_list["status"] == 200, _ck_list)
        if _ck_list["status"] == 200:
            check("盘点作废：列表不再显示作废单",
                  all(row["id"] != _ck_a_id for row in _ck_list["data"]["data"]), _ck_list["data"])
        _ck_det = api_call("GET", "api/check-orders/%d" % _ck_a_id)
        check("盘点作废：作废单详情 404", _ck_det["status"] == 404, _ck_det)
        _ck_b = api_call("POST", "api/check-orders/", {"warehouse_id": whid})
        check("盘点作废：创建盘点单 B", _ck_b["status"] in (200, 201), _ck_b)
        if _ck_b["status"] in (200, 201):
            _ck_b_no = _ck_b["data"]["order_no"]
            check("盘点作废：当天新单号不复用", _ck_b_no != _ck_a_no, (_ck_a_no, _ck_b_no))
            api_call("DELETE", "api/check-orders/%d" % _ck_b["data"]["id"])

    # ---------- 申请数量下限 1：0.5 拒绝、1.5 通过（复核 2026-12 P2） ----------
    _q05 = api_call("POST", "api/requests/", {
        "applicant_name": "数量下限E2E", "contact": "", "description": "0.5 应被拒",
        "warehouse_id": whid, "items": [{"barcode": "8888001", "quantity": 0.5}]})
    check("数量下限：0.5 提交被拒（422）", _q05["status"] == 422, _q05)
    _q15 = api_call("POST", "api/requests/", {
        "applicant_name": "数量下限E2E", "contact": "", "description": "1.5 应通过",
        "warehouse_id": whid, "items": [{"barcode": "8888001", "quantity": 1.5}]})
    check("数量下限：1.5 提交通过（201，保留小数）", _q15["status"] == 201, _q15)
    if _q15["status"] == 201:
        api_call("POST", "api/requests/%d/status" % _q15["data"]["id"], {"status": "rejected"})

    # ---------- 入库库位：库位列表迟到不覆盖手选（复核 2026-12 P1） ----------
    _loc_b1 = api_call("POST", "api/locations/", {"warehouse_id": whid, "location_code": "B1", "name": "库位B1"})
    _inb_draft = api_call("POST", "api/inbound-orders/", {})
    _loc_created = _loc_b1["status"] in (200, 201)
    _draft_created = _inb_draft["status"] in (200, 201)
    check("入库库位：创建测试库位 B1", _loc_created, _loc_b1)
    check("入库库位：创建测试入库单", _draft_created, _inb_draft)
    try:
        if _loc_created and _draft_created:
            _inb_draft_id = _inb_draft["data"]["id"]
            _add_item = page.locator('#orderDetailActions button[data-act="add-item"]')
            _b1_option = page.locator('#locationCode option[value="B1"]')
            page.goto(BASE + "/inbound.html?orderId=" + str(_inb_draft_id))
            _add_item.click()
            _b1_option.wait_for(state="attached")
            page.click("#closeItemModal")
            page.click('#orderTableBody button[data-act="view"][data-id="%d"]' % _inb_draft_id)

            # 先扣住第二次库位列表响应，等手选后放行。标记旧选项以确认页面已重建列表。
            _b1_option.evaluate("(option) => { option.dataset.beforeRefresh = 'true'; }")
            page.evaluate("""() => {
                const originalFetch = window.fetch;
                window.fetch = (url, ...args) => {
                    const response = originalFetch.call(window, url, ...args);
                    if (new URL(url, window.location.href).pathname !== '/api/locations/') return response;
                    window.fetch = originalFetch;
                    const release = new Promise(resolve => { window.releaseTestLocationLoad = resolve; });
                    return Promise.all([response, release]).then(([result]) => result);
                };
            }""")
            _add_item.click()
            page.wait_for_function("() => typeof window.releaseTestLocationLoad === 'function'")
            page.select_option("#locationCode", "B1")
            page.evaluate("() => { window.releaseTestLocationLoad(); delete window.releaseTestLocationLoad; }")
            page.locator('#locationCode option[data-before-refresh]').wait_for(state="detached")
            _kept = page.locator("#locationCode").input_value()
            check("入库库位：库位列表迟到不清空/不覆盖手选（B1）", _kept == "B1", _kept)
    finally:
        if _draft_created:
            api_call("DELETE", "api/inbound-orders/%d" % _inb_draft["data"]["id"])
        if _loc_created:
            api_call("DELETE", "api/locations/%d" % _loc_b1["data"]["id"])

    # 返回申请管理页，后续双仓审批段落依赖 #recentBody
    page.goto(BASE + "/request-admin.html")
    try:
        page.wait_for_selector("#recentBody tr", timeout=15000)
    except Exception:
        diag_recent("1022-近期列表")
        raise

    # ---------- 双仓审批（2026-12：申请列表按当前仓库隔离） ----------
    # 当前在一号仓：二号仓的 -0002、未指定仓库的 -0003 都不应出现在列表里
    _wh1_texts = page.evaluate("""() => Array.from(document.querySelectorAll('#recentBody tr')).map(t => t.innerText)""")
    check("双仓隔离：一号仓列表不含二号仓申请单（-0002）",
          not any("-0002" in t for t in _wh1_texts), _wh1_texts)
    check("双仓隔离：一号仓列表不含未指定仓库申请单（-0003）",
          not any("-0003" in t for t in _wh1_texts), _wh1_texts)
    _lst2 = api_call("GET", "api/requests/?warehouse_id=%d" % whid2)
    check("双仓隔离：显式按二号仓查询能取到 -0002",
          any(str(x.get("reference", "")).endswith("-0002") for x in (_lst2["data"] or [])), _lst2["data"])

    # 切到二号仓：列表出现 -0002，再验证审批扣减二号仓库存
    page.click("#warehouseSelector")
    page.wait_for_selector("#warehouseList div", timeout=5000)
    page.locator("#warehouseList div", has_text="二号仓").first.click()
    wait_js(page, "() => (document.getElementById('currentWarehouse')||{}).textContent === '二号仓'", timeout_ms=20000)
    page.wait_for_function(
        "() => Array.from(document.querySelectorAll('#recentBody tr')).some(t => t.innerText.includes('-0002'))",
        timeout=15000)
    check("双仓隔离：切到二号仓后列表显示 -0002", True)

    # 取 -0002 申请单 id（二号仓 密封圈 x50）
    r3_id = page.evaluate("""() => {
        const trs = Array.from(document.querySelectorAll('#recentBody tr'));
        const t = trs.find(tr => tr.innerText.includes('-0002'));
        if (!t) return null;
        const btn = t.querySelector('button[data-act]');
        return btn ? parseInt(btn.dataset.id, 10) : null;
    }""")
    check("双仓审批：取到二号仓申请单 id（-0002）", r3_id is not None, r3_id)
    if r3_id is not None:
        st_before = stock_of("8888002", whid2)
        r3 = api_call("POST", "api/requests/%d/status" % r3_id, {"status": "approved"})
        check("双仓审批：二号仓申请单通过（200）", r3["status"] == 200, r3)
        check("双仓审批：响应含申请仓库名（二号仓）",
              r3["data"] is not None and r3["data"].get("warehouse_name") == "二号仓", r3)
        _v = stock_of("8888002", whid2)
        check("双仓审批：二号仓 密封圈 100→50（扣 50）", _v == st_before - 50, _v)
        check("双仓审批：一号仓库存完全不受影响（轴承 9 / 垫片 2）",
              stock_of("8888001", whid) == 9.0 and stock_of("8888003", whid) == 2.0,
              (stock_of("8888001", whid), stock_of("8888003", whid)))
        r3b = api_call("POST", "api/requests/%d/status" % r3_id, {"status": "approved"})
        check("双仓审批：重复通过被拦截（409），不二次扣减",
              r3b["status"] == 409 and stock_of("8888002", whid2) == st_before - 50, (r3b, stock_of("8888002", whid2)))

    # 切回一号仓（后续「未分配仓库」与归档段落依赖一号仓视图）
    page.click("#warehouseSelector")
    page.wait_for_selector("#warehouseList div", timeout=5000)
    page.locator("#warehouseList div", has_text="一号仓").first.click()
    wait_js(page, "() => (document.getElementById('currentWarehouse')||{}).textContent === '一号仓'", timeout_ms=20000)

    # 多仓环境未指定仓库的申请单 → 仅管理员在「未分配仓库」视图可见；审批必须 400（无法确定扣哪个仓），库存不动
    page.select_option("#filterScope", "0")
    page.wait_for_function(
        "() => Array.from(document.querySelectorAll('#recentBody tr')).some(t => t.innerText.includes('-0003'))",
        timeout=15000)
    check("多仓拦截：管理员切到「未分配仓库」视图后可见 -0003", True)
    r4_id = page.evaluate("""() => {
        const trs = Array.from(document.querySelectorAll('#recentBody tr'));
        const t = trs.find(tr => tr.innerText.includes('-0003'));
        if (!t) return null;
        const btn = t.querySelector('button[data-act]');
        return btn ? parseInt(btn.dataset.id, 10) : null;
    }""")
    check("多仓拦截：取到未指定仓库申请单 id（-0003）", r4_id is not None, r4_id)
    if r4_id is not None:
        r4 = api_call("POST", "api/requests/%d/status" % r4_id, {"status": "approved"})
        check("多仓拦截：未指定仓库审批被拒（400）", r4["status"] == 400, r4)
        check("多仓拦截：信息提示无法确定扣减仓库",
              r4["data"] is not None and "无法确定" in str(r4["data"].get("detail", "")), r4)
        check("多仓拦截：两仓库存均不变（轴承 9 / 密封圈 50）",
              stock_of("8888001", whid) == 9.0 and stock_of("8888002", whid2) == 50.0,
              (stock_of("8888001", whid), stock_of("8888002", whid2)))

    # 视图复位到"当前仓库"（后续归档 Tab 与不足拦截段落按一号仓校验）
    page.select_option("#filterScope", "")
    page.wait_for_function(
        "() => !Array.from(document.querySelectorAll('#recentBody tr')).some(t => t.innerText.includes('-0003'))",
        timeout=15000)

    # 库存不足 → 通过被拦截（400），库存不变、申请单仍待处理
    nr = api_call("POST", "api/requests/", {
        "applicant_name": "API测试员", "contact": "api@test.com",
        "description": "超额申请（轴承 99，库存只有 9）",
        "warehouse_id": whid,
        "items": [{"barcode": "8888001", "quantity": 99}]})
    check("不足拦截：超额申请可提交（待处理）", nr["status"] == 201, nr)
    if nr["status"] == 201:
        over_id = nr["data"]["id"]
        ro = api_call("POST", "api/requests/%d/status" % over_id, {"status": "approved"})
        check("不足拦截：通过被拦截（400）", ro["status"] == 400, ro)
        check("不足拦截：信息含需要/现有数量",
              ro["data"] is not None and "库存不足" in str(ro["data"].get("detail", ""))
              and "需要" in str(ro["data"].get("detail", "")), ro)
        _v = stock_of("8888001", whid)
        check("不足拦截：库存不变（一号仓轴承仍 9）", _v == 9.0, _v)
        lst = api_call("GET", "api/requests/")
        row = [x for x in (lst["data"] or []) if x["id"] == over_id]
        check("不足拦截：申请单仍为待处理", bool(row) and row[0]["status"] == "pending", row)

    # 驳回 → 不动库存；重复驳回被拦截
    nr2 = api_call("POST", "api/requests/", {
        "applicant_name": "API测试员", "contact": "api2@test.com",
        "description": "驳回流程（垫片 1）",
        "warehouse_id": whid,
        "items": [{"barcode": "8888003", "quantity": 1}]})
    if nr2["status"] == 201:
        rej_id = nr2["data"]["id"]
        before = stock_of("8888003", whid)
        rr = api_call("POST", "api/requests/%d/status" % rej_id, {"status": "rejected"})
        check("驳回：驳回成功（200）", rr["status"] == 200, rr)
        check("驳回：库存不变（一号仓垫片仍 %s）" % before, stock_of("8888003", whid) == before, stock_of("8888003", whid))
        rr2 = api_call("POST", "api/requests/%d/status" % rej_id, {"status": "rejected"})
        check("状态机：重复驳回被拦截（409）", rr2["status"] == 409, rr2)

    # 无货物明细的申请单 → 通过仅留痕，不动库存
    nr3 = api_call("POST", "api/requests/", {
        "applicant_name": "API测试员", "contact": "api3@test.com",
        "description": "无货物明细的申请（通过仅留痕）",
        "warehouse_id": whid})
    if nr3["status"] == 201:
        noitem_id = nr3["data"]["id"]
        rn = api_call("POST", "api/requests/%d/status" % noitem_id, {"status": "approved"})
        check("无明细：通过成功（200，仅留痕）", rn["status"] == 200, rn)

    # ================= 4. 归档 Tab：只读详情 =================
    page.click("#tabArchived")
    page.wait_for_selector("#archivedBody tr")
    arow = page.locator("#archivedBody tr").first
    check("归档 Tab：有归档记录行", "APP-" in arow.inner_text())
    check("归档 Tab：归档行显示申请仓库（一号仓）", "一号仓" in arow.inner_text(), arow.inner_text())
    arow.click()
    page.wait_for_selector("#detailModal:not(.hidden)")
    check("归档详情：弹窗打开", page.is_visible("#detailModal"))
    info_txt = page.locator("#detailInfo").inner_text()
    check("归档详情：显示归档批次/归档时间", "归档批次" in info_txt and "归档时间" in info_txt, info_txt)
    check("归档详情：显示申请仓库（一号仓）", "一号仓" in page.locator("#detailInfo").inner_text(),
          page.locator("#detailInfo").inner_text())
    aitems = page.locator("#detailItemsBody tr")
    check("归档详情：明细 1 行（测试垫片 x1）",
          aitems.count() == 1 and "测试垫片" in aitems.nth(0).inner_text() and "1 片" in aitems.nth(0).inner_text(),
          aitems.first.inner_text() if aitems.count() else "empty")
    check("归档详情：归档单无处理按钮（只读）",
          not page.is_visible("#detailApproveBtn") and not page.is_visible("#detailRejectBtn"))
    page.keyboard.press("Escape")
    page.wait_for_selector("#detailModal", state="hidden", timeout=3000)
    check("详情弹窗：Esc 可关闭", True)

    # ================= 5. 查看按钮（CSP 禁止内联事件处理器，动态按钮须事件委托） =================
    # 背景故障：出库单/入库单页 onclick= 内联处理器被 CSP 静默拦截，点"查看"无任何反应。
    # 本段逐页真实点击"查看/打印"按钮，断言弹窗/面板出现，且全程无 CSP 违规。
    _csp_errs = []
    def _on_console(msg):
        if msg.type in ("error", "warning") and "Content Security Policy" in msg.text:
            _csp_errs.append(msg.text)
    page.on("console", _on_console)
    try:
        # 出库单
        page.goto(BASE + "/outbound.html")
        page.wait_for_selector("#orderTableBody tr", timeout=15000)
        page.locator("#orderTableBody button:has-text('查看')").first.click()
        page.wait_for_selector("#orderDetailModal:not(.hidden)", timeout=5000)
        _od = page.locator("#orderDetailContent").inner_text()
        check("出库单页：点'查看'弹窗打开且含单号/明细", "单号" in _od and "明细" in _od, _od[:80])
        page.locator("#closeDetailModal").click()
        page.wait_for_selector("#orderDetailModal", state="hidden", timeout=5000)
        # 入库单
        page.goto(BASE + "/inbound.html")
        page.wait_for_selector("#orderTableBody tr", timeout=15000)
        page.locator("#orderTableBody button:has-text('查看')").first.click()
        page.wait_for_selector("#orderDetailModal:not(.hidden)", timeout=5000)
        _id = page.locator("#orderDetailContent").inner_text()
        check("入库单页：点'查看'弹窗打开且含单号/明细", "单号" in _id and "明细" in _id, _id[:80])
        page.locator("#closeDetailModal").click()
        page.wait_for_selector("#orderDetailModal", state="hidden", timeout=5000)
        # 库存页
        page.goto(BASE + "/stock.html")
        page.wait_for_selector("#stockTableBody tr", timeout=15000)
        page.locator("#stockTableBody button:has-text('查看')").first.click()
        page.wait_for_selector("#stockDetailModal:not(.hidden)", timeout=5000)
        check("库存页：点'查看'弹窗打开", page.is_visible("#stockDetailModal"))
        page.locator("#closeDetailModal").click()
        page.wait_for_selector("#stockDetailModal", state="hidden", timeout=5000)
        # 库位页
        page.goto(BASE + "/location.html")
        page.wait_for_selector("#locationTableBody tr", timeout=15000)
        page.locator("#locationTableBody button:has-text('打印')").first.click()
        page.wait_for_selector("#printModal:not(.hidden)", timeout=5000)
        check("库位页：点'打印'弹窗打开", page.is_visible("#printModal"))
        page.locator("#cancelPrintBtn").click()
        page.wait_for_selector("#printModal", state="hidden", timeout=5000)
        # 盘点页
        ck = api_call("POST", "api/check-orders/", {"warehouse_id": whid})
        check("盘点页：可创建盘点单（供查看按钮验证）", ck["status"] in (200, 201), ck)
        page.goto(BASE + "/check.html")
        page.wait_for_selector("#checkOrdersTableBody tr", timeout=15000)
        # 评审第 8 轮 P1 回归：统计卡片必须与接口一致（此前 seq 未定义导致统计永不更新）
        _today = page.evaluate("() => new Date().toISOString().split('T')[0]")
        _ck_list = api_call("GET", "api/check-orders/?start_date=%s&end_date=%s" % (_today, _today))
        _ck_rows = (_ck_list.get("data") or {}).get("data") if isinstance(_ck_list.get("data"), dict) else None
        _ck_count = len(_ck_rows) if isinstance(_ck_rows, list) else -1
        _stats_ok = False
        if _ck_count >= 1:
            try:
                wait_js(page, "() => ((document.getElementById('todayCheckOrders')||{}).textContent||'').trim() === " + repr(str(_ck_count)), timeout_ms=8000)
                _stats_ok = True
            except Exception:
                _stats_ok = False
        _today_card = page.locator("#todayCheckOrders").inner_text().strip()
        check("盘点页：今日盘点单统计卡片与接口一致（非空且数值匹配）",
              _stats_ok and _today_card == str(_ck_count), f"card={_today_card} api={_ck_count}")
        page.locator("#checkOrdersTableBody button:has-text('查看')").first.click()
        page.wait_for_timeout(800)
        _ci = page.locator("#currentOrderInfo").inner_text()
        check("盘点页：点'查看'载入单据信息（单号-仓库）", "-" in _ci and len(_ci) > 3, _ci)
        # 评审第 8 轮 P1：切仓必须关闭旧仓库盘点单详情，且完成按钮禁用
        page.click("#warehouseSelector")
        page.wait_for_selector("#warehouseList div", timeout=5000)
        page.locator("#warehouseList div", has_text=_w2_name).first.click()
        wait_js(page, "() => (document.getElementById('currentWarehouse')||{}).textContent === " + repr(_w2_name), timeout_ms=20000)
        page.wait_for_timeout(600)
        _chk_cleared = page.evaluate("""() => ({
            sectionHidden: (document.getElementById('checkOperationSection')||{}).classList.contains('hidden'),
            completeDisabled: (document.getElementById('completeOrderBtn')||{}).disabled === true,
            infoEmpty: ((document.getElementById('currentOrderInfo')||{}).textContent || '') === ''
        })""")
        check("盘点页：切仓后旧盘点单详情关闭、完成按钮禁用、单号清空",
              _chk_cleared["sectionHidden"] and _chk_cleared["completeDisabled"] and _chk_cleared["infoEmpty"],
              str(_chk_cleared))
        # 切回一号仓（环境复原）
        page.click("#warehouseSelector")
        page.wait_for_selector("#warehouseList div", timeout=5000)
        page.locator("#warehouseList div", has_text=_w1_name).first.click()
        wait_js(page, "() => (document.getElementById('currentWarehouse')||{}).textContent === " + repr(_w1_name), timeout_ms=20000)
        # 全程无 CSP 违规（内联事件处理器被拦截的典型报错）
        check("CSP：5 个页面点击操作全程无 CSP 违规", not _csp_errs, _csp_errs[:2])
    finally:
        page.remove_listener("console", _on_console)

    # ================= N. dashboard 嵌入模式：货物 Excel 导出（回归） =================
    # 线上 bug：iframe 内点"导出货物"后下载被 SPA 钩子拦截、页面跳回主页（dashboard-view）。
    page.goto(BASE + "/dashboard.html?view=goods.html")
    frame = page.frame(name="spaViewFrame")
    frame.wait_for_selector("#exportGoodsBtn", timeout=20000)
    with page.expect_download(timeout=30000) as dl_info:
        frame.locator("#exportGoodsBtn").click()
    download = dl_info.value
    check("嵌入导出：下载事件触发且文件名为 goods_export.xlsx",
          download.suggested_filename == "goods_export.xlsx", download.suggested_filename)
    page.wait_for_timeout(300)
    _frame_url = frame.evaluate("() => location.href")
    check("嵌入导出：导出后仍停留在 goods.html（未跳回主页）",
          "goods.html" in _frame_url, _frame_url)

    # ================= N2. dashboard 嵌入模式：库存 Excel 导出（回归，同根因） =================
    page.goto(BASE + "/dashboard.html?view=stock.html")
    frame = page.frame(name="spaViewFrame")
    frame.wait_for_selector("#stockTableBody tr", timeout=20000)
    with page.expect_download(timeout=30000) as dl_info:
        frame.locator("#exportStockBtn").click()
    download = dl_info.value
    check("嵌入导出：库存导出下载事件触发（库存导出_*.xlsx/csv）",
          download.suggested_filename.startswith("库存导出_"), download.suggested_filename)
    page.wait_for_timeout(300)
    _frame_url = frame.evaluate("() => location.href")
    check("嵌入导出：库存导出后仍停留在 stock.html（未跳回主页）",
          "stock.html" in _frame_url, _frame_url)

    # ================= N3. dashboard 嵌入模式：货物 Excel 导入（file input 路径回归） =================
    # 导入走 input[type=file] + FormData，不经锚点点击，理论上不受 SPA 钩子影响，实测确认。
    import openpyxl
    _imp_barcode = "IMP-E2E-%s" % time.strftime("%Y%m%d%H%M%S")
    _imp_path = os.path.join(tempfile.gettempdir(), "wms_import_e2e.xlsx")
    _wb = openpyxl.Workbook()
    _ws = _wb.active
    _ws.append(["条码", "货物名称", "规格型号", "单位", "单价"])
    _ws.append([_imp_barcode, "E2E导入货物", "测试规格", "个", 12.5])
    _wb.save(_imp_path)

    page.goto(BASE + "/dashboard.html?view=goods.html")
    frame = page.frame(name="spaViewFrame")
    frame.wait_for_selector("#exportGoodsBtn", timeout=20000)
    frame.locator("#importGoodsBtn").click()
    frame.wait_for_selector("#importFile", state="visible", timeout=5000)
    frame.locator("#importFile").set_input_files(_imp_path)
    frame.locator("#confirmImportBtn").click()
    frame.wait_for_selector("#importResult:not(.hidden)", timeout=20000)
    _imp_txt = frame.locator("#importResult").inner_text()
    check("嵌入导入：导入结果提示成功且含 1 条", "成功导入 1 条" in _imp_txt, _imp_txt[:120])
    frame.wait_for_selector(f"#goodsTableBody tr:has-text('{_imp_barcode}')", timeout=10000)
    check("嵌入导入：新货物行出现在列表", True)
    _frame_url = frame.evaluate("() => location.href")
    check("嵌入导入：导入后仍停留在 goods.html（未跳回主页）",
          "goods.html" in _frame_url, _frame_url)

    browser.close()

fails = [n for n, ok in results if not ok]
print(f"\n===== Playwright E2E：{len(results) - len(fails)}/{len(results)} 通过 =====")
for n in fails:
    print("  失败:", n)
sys.exit(1 if fails else 0)
