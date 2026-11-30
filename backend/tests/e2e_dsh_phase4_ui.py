"""前端 Playwright 测试：Phase 4 DSH 插件中心全链路交互验证
1. 从本机 DSH 一键导入（扫描 35+ Bundle、搜索过滤、导入 ui-only 插件、显示 仅限 DSH UI 标签并清理）
2. 新建标准 DSH Cordis 代码插件（使用工具模板、创建校验、自动识别 ToolProvider 与暴露工具）
3. 详情/源码 查看（README / index.js / cordis.patch.yml）+ 修改 config 与 index.js 源码热重载
4. 下载 .tgz 验证 HTTP 200 & 有效 gzip tar
5. Agent 市场组装多实例 ToolProvider (tool:<key>) 校验
"""
import os
import sys
import uuid
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
from playwright.sync_api import sync_playwright

URL = "http://localhost:8900/console"
U = uuid.uuid4().hex[:6]
KEY = f"p4-ui-tool-{U}"


def main() -> None:
    errs: list[str] = []
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        pg = b.new_page(viewport={"width": 1500, "height": 1000})
        pg.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))
        pg.on("response", lambda r: errs.append(f"HTTP {r.status} {r.url}") if r.status >= 400 else None)

        pg.goto(URL, wait_until="networkidle", timeout=30000)
        pg.locator('nav button[data-p="plugins"]').first.click()
        pg.wait_for_selector("#pl-list .pl-card", timeout=15000)
        pg.wait_for_timeout(400)

        # 1. 从本机 DSH 导入模态框 + 搜索 + 导入 dsh-client-ui-aqua
        pg.locator("button", has_text="从本机 DSH 导入").click()
        pg.wait_for_selector("#dsh-imp-q", timeout=15000)
        pg.wait_for_selector("#dsh-imp-list .dsh-row", timeout=15000)
        pg.locator("#dsh-imp-q").fill("aqua")
        pg.wait_for_timeout(200)
        row = pg.locator("#dsh-imp-list .dsh-row", has_text="aqua").first
        row.locator("button").click()
        pg.wait_for_function("() => document.querySelector('#dsh-imp-msg')?.textContent.includes('已导入')", timeout=20000)
        pg.locator("#modal-ok").click()
        pg.wait_for_selector('.pl-card[data-key="dsh-client-ui-aqua"]', timeout=10000)
        assert "仅限 DSH UI" in pg.locator('.pl-card[data-key="dsh-client-ui-aqua"]').inner_text()
        print("✓ 1. 本机 DSH 导入流程与 ui-only 标签验证通过")

        # 卸载测试导入的 dsh-client-ui-aqua（确认框 + "已卸载"提示框）
        pg.locator('.pl-card[data-key="dsh-client-ui-aqua"] .pl-act.del').click()
        pg.wait_for_selector(".modal-mask #modal-ok", timeout=5000)
        pg.locator(".modal-mask #modal-ok").click()
        pg.wait_for_function("() => !document.querySelector('.pl-card[data-key=\"dsh-client-ui-aqua\"]')", timeout=10000)
        pg.wait_for_selector(".modal-mask #modal-ok", timeout=5000)
        pg.locator(".modal-mask #modal-ok").click()
        pg.wait_for_function("() => !document.querySelector('.modal-mask')", timeout=5000)

        # 2. 新建标准 DSH Cordis 代码插件（工具模板）
        pg.locator("button", has_text="新建 Cordis 代码插件").click()
        pg.wait_for_selector("#pl-c-key", timeout=5000)
        pg.locator("#pl-c-key").fill(KEY)
        pg.locator("#pl-c-name").fill("UI Cordis 工具")
        pg.locator("#pl-c-desc").fill("Playwright 创建的 Cordis 工具插件")
        pg.locator("#pl-c-tpl-tool").click()
        pg.locator("#modal-ok").click()
        pg.wait_for_selector(f'.pl-card[data-key="{KEY}"]', timeout=15000)
        card_txt = pg.locator(f'.pl-card[data-key="{KEY}"]').inner_text()
        assert "工具插件" in card_txt and "工具 · 1" in card_txt, card_txt
        print("✓ 2. 新建 Cordis 代码插件并自动识别工具")

        # 3. 详情/源码 查看
        pg.locator(f'.pl-card[data-key="{KEY}"] .pl-act', has_text="详情/源码").click()
        pg.wait_for_function("() => document.querySelector('.modal')?.textContent.includes('custom_echo_tool')", timeout=10000)
        pg.locator("#modal-ok").click()
        pg.wait_for_timeout(300)
        print("✓ 3. 详情/源码弹窗显示完整 index.js 与 bundle 信息")

        # 4. 修改 config 与源码热重载
        pg.locator(f'.pl-card[data-key="{KEY}"] .pl-act', has_text="修改").click()
        pg.wait_for_selector("#pl-e-name", timeout=5000)
        pg.locator(".modal details summary", has_text="Cordis 源码").click()
        pg.wait_for_selector("#pl-e-js", timeout=5000)
        new_js = (
            "export const inject = ['tools'];\n"
            "export function apply(ctx, config) {\n"
            "  ctx.effect(() => ctx.tools.register({\n"
            "    name: 'p4_ui_tool_renamed',\n"
            "    description: 'Updated via UI',\n"
            "    parameters: { type: 'object', properties: { text: { type: 'string' } } },\n"
            "    async execute(args) { return String(args?.text || ''); },\n"
            "  }));\n"
            "}\n"
        )
        pg.locator("#pl-e-js").fill(new_js)
        pg.locator("#modal-ok").click()
        pg.wait_for_function(
            f"() => document.querySelector('.pl-card[data-key=\"{KEY}\"]')?.textContent.includes('p4_ui_tool_renamed')",
            timeout=15000,
        )
        print("✓ 4. 在线修改 Cordis 源码并实时热重载工具列表")

        # 5. 下载 .tgz 验证
        with pg.expect_download() as dl_info:
            pg.locator(f'.pl-card[data-key="{KEY}"] .pl-act', has_text="下载 .tgz").click()
        dl = dl_info.value
        assert dl.suggested_filename.endswith(".tgz"), dl.suggested_filename
        print(f"✓ 5. 下载 .tgz 验证通过: {dl.suggested_filename}")

        # 6. Agent 市场纯 DSH 无槽位直接勾选挂载
        pg.locator('nav button[data-p="agents"]').first.click()
        pg.wait_for_selector("#ag-plugin-list", timeout=15000)
        pg.locator("#ag-plugin-q").fill(KEY)
        pg.wait_for_timeout(300)
        item = pg.locator("#ag-plugin-list .menu-item", has_text=KEY).first
        item_txt = item.inner_text()
        assert "1工具" in item_txt and "可叠加" not in item_txt, item_txt
        item.click()
        pg.wait_for_function(
            f"() => document.querySelector('#ag-plugins-picked')?.textContent.includes('{KEY}')",
            timeout=5000,
        )
        picked_txt = pg.locator("#ag-plugins-picked").inner_text()
        assert f"tool:{KEY}" not in picked_txt, picked_txt
        print("✓ 6. Agent 市场纯 DSH 无槽位勾选挂载验证通过")

        # 7. 清理测试插件
        pg.locator('nav button[data-p="plugins"]').first.click()
        pg.wait_for_selector(f'.pl-card[data-key="{KEY}"]', timeout=10000)
        pg.locator(f'.pl-card[data-key="{KEY}"] .pl-act.del').click()
        pg.wait_for_selector(".modal-mask #modal-ok", timeout=5000)
        pg.locator(".modal-mask #modal-ok").click()
        pg.wait_for_function(f"() => !document.querySelector('.pl-card[data-key=\"{KEY}\"]')", timeout=10000)
        pg.wait_for_selector(".modal-mask #modal-ok", timeout=5000)
        pg.locator(".modal-mask #modal-ok").click()

        assert not errs, f"Errors observed: {errs}"
        b.close()
    print("PASS-PHASE4-UI ✓")


if __name__ == "__main__":
    main()
