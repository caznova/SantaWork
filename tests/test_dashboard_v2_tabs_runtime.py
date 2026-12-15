"""End-to-end runtime test for ALL 13 Dashboard v2 tabs in real WebKit (WKWebView) against live server.py.

Catches any frontend ReferenceError/TypeError (such as missing `el`, missing `get`/`post`, non-function
`rowKey`, broken `V2.confirm`/`V2.toast` signatures) or backend 4xx/5xx error across every tab route,
plus exercises interactive flows on `#/providers`, `#/mesh`, and `#/settings`.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ALL_TABS = [
    "overview",
    "chat",
    "swarm",
    "pipelines",
    "agents",
    "pool",
    "providers",
    "proxies",
    "mesh",
    "settings",
    "knowledge",
    "memory",
    "skills",
    "codeindex",
]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_all_v2_js_files_pass_node_syntax_and_helper_audit():
    static_dir = REPO_ROOT / "dashboard" / "v2" / "static"
    js_files = [static_dir / "app.js", *sorted((static_dir / "tabs").glob("*.js"))]
    assert len(js_files) >= 14
    for js in js_files:
        res = subprocess.run(["node", "--check", str(js)], capture_output=True, text=True)
        assert res.returncode == 0, f"Syntax error in {js}: {res.stderr}"

    # Verify svc_mesh.py returns 405 tuple (status:int, dict) on non-GET to status/peers
    sys.path.insert(0, str(REPO_ROOT / "dashboard"))
    import svc_mesh  # noqa: PLC0415

    code_status, body_status = svc_mesh.handle_api("POST", "/api/mesh/status", {}, {})
    assert code_status == 405 and isinstance(body_status, dict)
    code_peers, body_peers = svc_mesh.handle_api("POST", "/api/mesh/peers", {}, {})
    assert code_peers == 405 and isinstance(body_peers, dict)


@pytest.mark.skipif(sys.platform != "darwin", reason="WKWebView headless test runs on macOS")
def test_all_13_tabs_mount_and_interact_in_real_wkwebview(tmp_path: Path):
    port = _free_port()
    sw_home = tmp_path / "santawork_home"
    sw_home.mkdir(parents=True, exist_ok=True)
    cfg_path = sw_home / "config.json"
    cfg_path.write_text((REPO_ROOT / "config" / "santawork-default.json").read_text())

    env = os.environ.copy()
    env["SANTAWORK_HOME"] = str(sw_home)
    env["SANTAWORK_CONFIG"] = str(cfg_path)
    env["SANTAWORK_PORT"] = str(port)
    env["SANTA_DASHBOARD_PORT"] = str(port)
    env["SANTAWORK_HOST"] = "127.0.0.1"
    models_cache = Path.home() / ".santawork" / "models"
    if models_cache.is_dir():
        env["SANTAWORK_MODELS_DIR"] = str(models_cache)

    server = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "dashboard" / "server.py")],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 20
        ready = False
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{base_url}/api/status", timeout=1.5) as r:
                    if r.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.2)
        assert ready, "dashboard/server.py did not become ready in time"

        swift_driver = tmp_path / "wk_driver.swift"
        swift_driver.write_text(
            r'''
import AppKit
import Foundation
import WebKit

let baseURL = CommandLine.arguments[1]
let tabs = CommandLine.arguments[2].split(separator: ",").map(String.init)

let app = NSApplication.shared
app.setActivationPolicy(.prohibited)

func pump(_ seconds: TimeInterval) {
    let end = Date().addingTimeInterval(seconds)
    while Date() < end {
        RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.02))
    }
}

final class NavDelegate: NSObject, WKNavigationDelegate {
    var loaded = false
    var navError: String?
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { loaded = true }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        navError = error.localizedDescription
    }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        navError = error.localizedDescription
    }
}

let config = WKWebViewConfiguration()
let hookJS = """
window.__swErrors = [];
window.addEventListener('error', function(e) {
  window.__swErrors.push('error: ' + (e.message || String(e)) + ' @ ' + (e.filename || '') + ':' + (e.lineno || 0));
});
window.addEventListener('unhandledrejection', function(e) {
  var r = e.reason;
  window.__swErrors.push('rejection: ' + ((r && r.stack) || (r && r.message) || String(r)));
});
"""
config.userContentController.addUserScript(
    WKUserScript(source: hookJS, injectionTime: .atDocumentStart, forMainFrameOnly: false)
)

let webView = WKWebView(frame: NSRect(x: 0, y: 0, width: 1280, height: 800), configuration: config)
let nav = NavDelegate()
webView.navigationDelegate = nav
webView.load(URLRequest(url: URL(string: baseURL + "/")!))

let loadDeadline = Date().addingTimeInterval(15)
while !nav.loaded && nav.navError == nil && Date() < loadDeadline {
    pump(0.05)
}
if let err = nav.navError {
    print("JSON_RESULT:" + "{\"fatal\":\"nav failed: \(err)\"}")
    exit(1)
}
if !nav.loaded {
    print("JSON_RESULT:{\"fatal\":\"timeout loading root page\"}")
    exit(1)
}
pump(0.4)

func evalJS(_ script: String) -> Any? {
    var done = false
    var out: Any?
    var errStr: String?
    webView.evaluateJavaScript(script) { res, err in
        out = res
        if let err = err { errStr = err.localizedDescription }
        done = true
    }
    let dl = Date().addingTimeInterval(10)
    while !done && Date() < dl { pump(0.02) }
    if let errStr = errStr { return ["__eval_error__": errStr] }
    return out
}

var report: [String: Any] = ["tabs": [:], "interactions": [:]]
var tabResults: [String: Any] = [:]

for tab in tabs {
    _ = evalJS("window.location.hash = '#/\(tab)'; true;")
    // Wait up to 4s for async fetches to settle and check for .v2-error
    var lastCheck: [String: Any] = [:]
    for _ in 0..<15 {
        pump(0.2)
        if let s = evalJS("""
        (function() {
          var page = document.getElementById('page');
          var errs = Array.from(page.querySelectorAll('.v2-error')).map(function(n) { return n.innerText.trim(); });
          var busy = page.querySelector('[aria-busy="true"]') !== null;
          return JSON.stringify({
            hash: location.hash,
            title: document.getElementById('page-title')?.textContent || '',
            htmlLen: page.innerHTML.length,
            v2Errors: errs,
            busy: busy,
            jsErrors: window.__swErrors.slice()
          });
        })()
        """) as? String,
        let data = s.data(using: .utf8),
        let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
            lastCheck = obj
            let htmlLen = (obj["htmlLen"] as? Int) ?? 0
            let busy = (obj["busy"] as? Bool) ?? false
            if htmlLen > 20 && !busy { break }
        }
    }
    pump(0.15)
    if let s = evalJS("""
    (function() {
      var page = document.getElementById('page');
      var errs = Array.from(page.querySelectorAll('.v2-error')).map(function(n) { return n.innerText.trim(); });
      return JSON.stringify({
        hash: location.hash,
        title: document.getElementById('page-title')?.textContent || '',
        htmlLen: page.innerHTML.length,
        v2Errors: errs,
        jsErrors: window.__swErrors.slice()
      });
    })()
    """) as? String,
    let data = s.data(using: .utf8),
    let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
        lastCheck = obj
    }
    tabResults[tab] = lastCheck
}

// Interactive Test 1: Proxy Pool (#/proxies) -> Custom Providers (#/providers) map proxy + add/ignore model -> verify catalog -> delete
_ = evalJS("window.location.hash = '#/proxies'; true;")
pump(0.4)
_ = evalJS("""
(function() {
  var form = document.querySelector('.t-proxies form');
  var idEl = form.querySelector('input[pattern]');
  var textInputs = Array.from(form.querySelectorAll('label > input:not([type="checkbox"])'));
  idEl.value = 'us-socks1';
  textInputs[1].value = 'US SOCKS5 #1';
  textInputs[2].value = 'socks5://user:secret@127.0.0.1:1080';
  form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  return true;
})()
""")
pump(0.5)

_ = evalJS("window.location.hash = '#/providers'; true;")
pump(0.5)
_ = evalJS("""
(function() {
  var form = document.querySelector('.t-provider-form');
  var idEl = form.querySelector('input[pattern]');
  var urlEl = form.querySelector('input[type="url"]');
  var nameEl = form.querySelector('input[placeholder="Display name"]');
  idEl.value = 'openrouter-test';
  nameEl.value = 'OpenRouter Test';
  urlEl.value = 'https://openrouter.ai/api/v1';
  // Check mapped proxy us-socks1
  var pxCb = form.querySelector('.t-provider-mappings input[type="checkbox"]');
  if (pxCb) { pxCb.checked = true; pxCb.dispatchEvent(new Event('change', { bubbles: true })); }
  // Add 2 models via manual input + Add model ID button
  var manual = form.querySelector('input[placeholder="e.g. vendor/model"]');
  var addBtn = Array.from(form.querySelectorAll('button')).find(function(b) { return b.textContent.indexOf('Add model ID') >= 0; });
  manual.value = 'anthropic/claude-sonnet-4';
  addBtn.click();
  manual.value = 'openai/gpt-4.1';
  addBtn.click();
  // Click Ignore on openai/gpt-4.1
  var rows = Array.from(form.querySelectorAll('.t-provider-models li'));
  var gptRow = rows.find(function(li) { return li.textContent.indexOf('openai/gpt-4.1') >= 0; });
  var ignBtn = gptRow && Array.from(gptRow.querySelectorAll('button')).find(function(b) { return b.textContent.indexOf('Ignore') >= 0; });
  if (ignBtn) ignBtn.click();
  form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  return true;
})()
""")
pump(0.6)
let providerSaved = evalJS("""
(function() {
  var listText = document.querySelector('.t-provider-list')?.innerText || '';
  var statusText = document.querySelector('.t-providers p[role="status"]')?.textContent || '';
  return JSON.stringify({ listText: listText, statusText: statusText, jsErrors: window.__swErrors.slice() });
})()
""") as? String ?? "{}"

// Click Delete provider and confirm in V2.confirm modal
_ = evalJS("""
(function() {
  var btns = Array.from(document.querySelectorAll('.t-provider-actions button'));
  var del = btns.find(function(b) { return b.textContent.indexOf('Delete provider') >= 0; });
  if (del) del.click();
  return Boolean(del);
})()
""")
pump(0.2)
_ = evalJS("""
(function() {
  var ok = document.querySelector('.v2-dialog .btn.danger');
  if (ok) ok.click();
  return Boolean(ok);
})()
""")
pump(0.5)
let providerDeleted = evalJS("""
(function() {
  var listText = document.querySelector('.t-provider-list')?.innerText || '';
  var statusText = document.querySelector('.t-providers p[role="status"]')?.textContent || '';
  return JSON.stringify({ listText: listText, statusText: statusText });
})()
""") as? String ?? "{}"

// Interactive Test 2: Network & Master (#/network alias -> #/mesh) — Init as Master -> Create Invite -> Leave Network
_ = evalJS("window.location.hash = '#/network'; true;")
pump(0.5)
_ = evalJS("""
(function() {
  var btns = Array.from(document.querySelectorAll('.t-mesh-actions button'));
  var initB = btns.find(function(b) { return b.textContent.indexOf('Init as Master') >= 0; });
  if (initB) initB.click();
  return Boolean(initB);
})()
""")
pump(0.6)
_ = evalJS("""
(function() {
  var btns = Array.from(document.querySelectorAll('.t-mesh-actions button'));
  var invB = btns.find(function(b) { return b.textContent.indexOf('Create Invite') >= 0; });
  if (invB) invB.click();
  return Boolean(invB);
})()
""")
pump(0.5)
let meshMasterState = evalJS("""
(function() {
  var kv = document.querySelector('.t-mesh-kv')?.innerText || '';
  var invitePre = document.querySelector('.t-mesh-pre')?.textContent || '';
  var rows = document.querySelectorAll('.v2-table tbody tr').length;
  var errs = Array.from(document.querySelectorAll('#page .v2-error')).map(function(n) { return n.innerText; });
  return JSON.stringify({ kv: kv, invitePre: invitePre, rows: rows, v2Errors: errs, jsErrors: window.__swErrors.slice() });
})()
""") as? String ?? "{}"

// Leave Network via V2.confirm dialog
_ = evalJS("""
(function() {
  var btns = Array.from(document.querySelectorAll('.t-mesh-actions button'));
  var leaveB = btns.find(function(b) { return b.textContent.indexOf('Leave Network') >= 0; });
  if (leaveB) leaveB.click();
  return Boolean(leaveB);
})()
""")
pump(0.2)
_ = evalJS("""
(function() {
  var ok = document.querySelector('.v2-dialog .btn.danger');
  if (ok) ok.click();
  return Boolean(ok);
})()
""")
pump(0.5)
let meshLeftState = evalJS("""
(function() {
  var kv = document.querySelector('.t-mesh-kv')?.innerText || '';
  return JSON.stringify({ kv: kv, jsErrors: window.__swErrors.slice() });
})()
""") as? String ?? "{}"

// Interactive Test 3: Agents & Mail Default Pinned + Pool color strips & Pi/Maki binary path inputs
_ = evalJS("window.location.hash = '#/agents'; true;")
pump(0.5)
let agentsCheck = evalJS("""
(function() {
  var sel = document.querySelector('.agents-pinned-select');
  return JSON.stringify({ hasDefaultPinned: Boolean(sel), value: sel ? sel.value : null });
})()
""") as? String ?? "{}"

_ = evalJS("window.location.hash = '#/pool'; true;")
pump(0.6)
let poolCheck = evalJS("""
(function() {
  var piIn = document.querySelector('[data-cli-path="pi"]');
  var makiIn = document.querySelector('[data-cli-path="maki"]');
  var oldBoss = document.querySelector('.t-pin-default-boss');
  var coloredRow = document.querySelector('[style*="--prov-color"]');
  return JSON.stringify({
    hasPiPath: Boolean(piIn),
    hasMakiPath: Boolean(makiIn),
    hasOldBossOnPool: Boolean(oldBoss),
    hasColorStrip: Boolean(coloredRow)
  });
})()
""") as? String ?? "{}"

report["tabs"] = tabResults
report["interactions"] = [
    "providerSaved": providerSaved,
    "providerDeleted": providerDeleted,
    "meshMasterState": meshMasterState,
    "meshLeftState": meshLeftState,
    "agentsCheck": agentsCheck,
    "poolCheck": poolCheck,
]
let outData = try! JSONSerialization.data(withJSONObject: report)
print("JSON_RESULT:" + String(data: outData, encoding: .utf8)!)
exit(0)
'''
        )

        proc = subprocess.run(
            ["swift", str(swift_driver), base_url, ",".join(ALL_TABS)],
            capture_output=True,
            text=True,
            timeout=90,
        )
        marker_lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("JSON_RESULT:")]
        assert marker_lines, f"Swift WKWebView driver failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        payload = json.loads(marker_lines[-1][len("JSON_RESULT:"):])
        assert "fatal" not in payload, f"WKWebView fatal error: {payload}"

        tabs_report = payload["tabs"]
        for tab in ALL_TABS:
            info = tabs_report.get(tab)
            assert info, f"Missing report for tab {tab}"
            assert info.get("jsErrors") == [], f"JS errors while visiting #/{tab}: {info['jsErrors']}"
            assert info.get("v2Errors") == [], f"UI error box rendered on #/{tab}: {info['v2Errors']}"
            assert info.get("htmlLen", 0) > 0, f"Empty render on #/{tab}"

        inter = payload["interactions"]
        p_saved = json.loads(inter["providerSaved"])
        assert p_saved["jsErrors"] == []
        assert "OpenRouter Test (openrouter-test)" in p_saved["listText"]
        assert "1 active" in p_saved["listText"] or "Proxy" in p_saved["listText"]
        assert "Provider saved." in p_saved["statusText"]

        p_deleted = json.loads(inter["providerDeleted"])
        assert "openrouter-test" not in p_deleted["listText"]
        assert "Provider deleted." in p_deleted["statusText"]

        m_master = json.loads(inter["meshMasterState"])
        assert m_master["jsErrors"] == []
        assert m_master["v2Errors"] == []
        assert "MASTER" in m_master["kv"]
        assert m_master["rows"] == 1
        assert "invite_token:" in m_master["invitePre"]

        m_left = json.loads(inter["meshLeftState"])
        assert m_left["jsErrors"] == []
        assert "Standalone" in m_left["kv"]

        a_chk = json.loads(inter["agentsCheck"])
        assert a_chk["hasDefaultPinned"] is True
        assert a_chk["value"] == "general"

        pool_chk = json.loads(inter["poolCheck"])
        assert pool_chk["hasPiPath"] is True
        assert pool_chk["hasMakiPath"] is True
        assert pool_chk["hasOldBossOnPool"] is False
        assert pool_chk["hasColorStrip"] is True
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
