#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
//! SantaWork Tauri v2 shell for Windows (.msi/.exe) and Linux (.AppImage/.deb).
//! Supervises dashboard/server.py in the background, shows Mission Control in the main window,
//! and keeps running in the system tray when the window is closed. Only tray "Quit SantaWork" exits.
//! Same contract as apps/macos and apps/desktop: $SANTAWORK_HOME/desktop.json, mesh machine switcher,
//! quick section jump, page zoom / text scale.

use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, OnceLock};
use std::thread;
use std::time::Duration;

use serde::Deserialize;
use serde_json::Value;
use tauri::menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem, Submenu};
use tauri::tray::TrayIconBuilder;
use tauri::webview::PageLoadEvent;
use tauri::{AppHandle, Manager, RunEvent, WindowEvent, Wry};
use tauri_plugin_clipboard_manager::ClipboardExt;
use tauri_plugin_opener::OpenerExt;

const DEFAULT_PORT: u16 = 19898;
const DEFAULT_HOST: &str = "127.0.0.1";
const LOG_MAX_BYTES: u64 = 1_000_000;
const ZOOM_LEVELS: &[f64] = &[0.5, 0.67, 0.75, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0];
const TEXT_SCALE_LEVELS: &[f64] = &[0.75, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0];
const SECTIONS: &[(&str, &str)] = &[
    ("Overview", "overview"),
    ("Swarm", "swarm"),
    ("Chat", "chat"),
    ("Agents", "agents"),
    ("Model Pools", "pool"),
    ("Proxy Pool", "proxies"),
    ("Memory", "memory"),
    ("Skills", "skills"),
    ("Code Index", "codeindex"),
    ("Network & Master", "mesh"),
    ("Settings", "settings"),
];
#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

// ---------------------------------------------------------------- configuration

#[derive(Debug, Clone, PartialEq)]
struct DesktopConfig {
    port: u16,
    host: String,
    remote_url: String,
    auto_start_server: bool,
    repo_root: String,
    page_zoom: f64,
    text_scale: f64,
}

fn valid_port(value: &Value) -> Option<u16> {
    match value {
        Value::Number(n) => n.as_u64(),
        Value::String(s) => s.trim().parse().ok(),
        _ => None,
    }
    .filter(|p| (1..=65535).contains(p))
    .map(|p| p as u16)
}

impl DesktopConfig {
    /// desktop.json values (invalid ones fall back to defaults) plus SANTAWORK_PORT / SANTAWORK_HOST overrides.
    fn from_json(raw: &Value, env: impl Fn(&str) -> Option<String>) -> Self {
        let text = |key: &str| raw.get(key).and_then(Value::as_str).unwrap_or("").to_string();
        let level = |key: &str, levels| normalized(raw.get(key).and_then(Value::as_f64).unwrap_or(1.0), levels);
        let host = text("host");
        let mut config = DesktopConfig {
            port: raw.get("port").and_then(valid_port).unwrap_or(DEFAULT_PORT),
            host: if host.is_empty() { DEFAULT_HOST.into() } else { host },
            remote_url: text("remote_url"),
            auto_start_server: raw.get("auto_start_server").and_then(Value::as_bool).unwrap_or(true),
            repo_root: text("repo_root"),
            page_zoom: level("page_zoom", ZOOM_LEVELS),
            text_scale: level("text_scale", TEXT_SCALE_LEVELS),
        };
        if let Some(port) = env("SANTAWORK_PORT").and_then(|p| valid_port(&Value::String(p))) {
            config.port = port;
        }
        if let Some(host) = env("SANTAWORK_HOST").filter(|h| !h.is_empty()) {
            config.host = host;
        }
        config
    }

    fn load() -> Self {
        let raw = fs::read_to_string(config_path()).ok().and_then(|s| serde_json::from_str(&s).ok()).unwrap_or(Value::Null);
        Self::from_json(&raw, |key| std::env::var(key).ok())
    }
}

static CONFIG: OnceLock<DesktopConfig> = OnceLock::new();

fn config() -> &'static DesktopConfig {
    CONFIG.get_or_init(DesktopConfig::load)
}

fn config_path() -> PathBuf {
    santawork_home().join("desktop.json")
}

/// Persist page_zoom / text_scale, keeping every other key. An unparseable desktop.json is left untouched.
fn save_view(zoom: f64, text: f64) {
    let path = config_path();
    let mut raw = match fs::read_to_string(&path) {
        Ok(s) => match serde_json::from_str::<Value>(&s) {
            Ok(Value::Object(map)) => map,
            _ => return,
        },
        Err(_) => serde_json::Map::new(),
    };
    raw.insert("page_zoom".into(), zoom.into());
    raw.insert("text_scale".into(), text.into());
    let _ = fs::create_dir_all(santawork_home());
    let tmp = path.with_extension("json.tmp");
    if let Ok(body) = serde_json::to_string_pretty(&Value::Object(raw)) {
        if fs::write(&tmp, body + "\n").is_ok() {
            let _ = fs::rename(&tmp, &path);
        }
    }
}

fn port() -> u16 {
    config().port
}

/// The web view always talks to loopback, even when the server binds 0.0.0.0 for LAN/Funnel.
fn origin() -> String {
    format!("http://127.0.0.1:{}", port())
}

fn dashboard_url() -> String {
    format!("{}/", origin())
}

fn port_open() -> bool {
    TcpStream::connect_timeout(&SocketAddr::from(([127, 0, 0, 1], port())), Duration::from_millis(500)).is_ok()
}

fn user_home() -> PathBuf {
    std::env::var_os("USERPROFILE").or_else(|| std::env::var_os("HOME")).map(PathBuf::from).unwrap_or_default()
}

fn santawork_home() -> PathBuf {
    std::env::var_os("SANTAWORK_HOME").map(PathBuf::from).unwrap_or_else(|| user_home().join(".santawork"))
}

// ---------------------------------------------------------------- zoom / text scale

/// Nearest stop; non-finite or out-of-range values reset to 1.0 (Steps.normalized in apps/macos).
fn normalized(value: f64, levels: &[f64]) -> f64 {
    if !value.is_finite() || value < levels[0] || value > levels[levels.len() - 1] {
        return 1.0;
    }
    *levels.iter().min_by(|a, b| (*a - value).abs().total_cmp(&(*b - value).abs())).unwrap()
}

fn step(value: f64, levels: &[f64], delta: i32) -> f64 {
    let index = levels.iter().position(|l| *l == normalized(value, levels)).unwrap_or(0) as i32 + delta;
    levels[index.clamp(0, levels.len() as i32 - 1) as usize]
}

// ponytail: keyboard shortcuts step zoom/text in-page only (no IPC to the remote-origin page), so they are not
// persisted to desktop.json; tray actions are. Add a Tauri command + capability for remote URLs to persist them.
// Text scale = root font-size % + --sw-text-scale; px-sized text ignores it (no native textZoom in WebView2/WebKitGTK).
const VIEW_JS: &str = "(function(z,t,Z,T){var w=window,d=document.documentElement;w.__swView={z:z,t:t};\
function apply(){var v=w.__swView;d.style.zoom=v.z===1?'':String(v.z);\
d.style.fontSize=v.t===1?'':(v.t*100)+'%';d.style.setProperty('--sw-text-scale',String(v.t));}\
apply();if(w.__swKeys)return;w.__swKeys=true;\
function step(l,v,s){var i=0;for(var j=0;j<l.length;j++)if(Math.abs(l[j]-v)<Math.abs(l[i]-v))i=j;\
return l[Math.max(0,Math.min(l.length-1,i+s))];}\
w.addEventListener('keydown',function(e){if(!(e.ctrlKey||e.metaKey))return;var c=e.code;\
var s=(c==='Equal'||c==='NumpadAdd')?1:(c==='Minus'||c==='NumpadSubtract')?-1:(c==='Digit0'||c==='Numpad0')?0:null;\
if(s===null)return;e.preventDefault();\
var v=w.__swView;if(e.altKey)v.t=s?step(T,v.t,s):1;else v.z=s?step(Z,v.z,s):1;apply();},true);\
})(__ARGS__);";

fn view_script(zoom: f64, text: f64) -> String {
    VIEW_JS.replace("__ARGS__", &format!("{zoom},{text},{ZOOM_LEVELS:?},{TEXT_SCALE_LEVELS:?}"))
}

// ---------------------------------------------------------------- mesh topology

#[derive(Deserialize, Default, Debug, Clone)]
#[serde(default)]
struct RawNode {
    node_id: Option<String>,
    node_name: Option<String>,
    role: Option<String>,
    is_self: Option<bool>,
    healthy: Option<bool>,
    latency_ms: Option<f64>,
}

/// /api/mesh/nodes (or the /api/mesh/status fallback: self + `peers`).
#[derive(Deserialize, Default, Debug)]
#[serde(default)]
struct MeshNodesPayload {
    node_id: Option<String>,
    node_name: Option<String>,
    role: Option<String>,
    mode: Option<String>,
    nodes: Option<Vec<RawNode>>,
    peers: Option<Vec<RawNode>>,
    master_node_id: Option<String>,
    master_healthy: Option<bool>,
    master_latency_ms: Option<f64>,
}

#[derive(Debug, Clone, PartialEq)]
struct MeshNode {
    node_id: String,
    node_name: String,
    role: &'static str,
    is_self: bool,
    healthy: Option<bool>,
    latency_ms: Option<f64>,
}

#[derive(Debug, Clone, PartialEq)]
struct MeshTopology {
    node_id: String,
    node_name: String,
    role: &'static str,
    nodes: Vec<MeshNode>,
}

impl Default for MeshTopology {
    fn default() -> Self {
        MeshTopology { node_id: String::new(), node_name: String::new(), role: "Standalone", nodes: Vec::new() }
    }
}

fn role_kind(role: Option<&str>) -> &'static str {
    let role = role.unwrap_or("").to_lowercase();
    if role.contains("master") || role.contains("primary") {
        "Master"
    } else if role.contains("peer") || role.contains("replica") {
        "Peer"
    } else {
        "Standalone"
    }
}

fn parse_mesh_nodes(body: &str) -> MeshTopology {
    let Ok(p) = serde_json::from_str::<MeshNodesPayload>(body) else {
        return MeshTopology::default();
    };
    let trim = |s: &Option<String>| s.as_deref().unwrap_or("").trim().to_string();
    let self_id = trim(&p.node_id);
    let role = p.role.clone().or(p.mode.clone());
    let self_name = Some(trim(&p.node_name)).filter(|n| !n.is_empty()).unwrap_or_else(|| self_id.clone());
    let mut raw = p.nodes.clone().filter(|n| !n.is_empty()).unwrap_or_default();
    if raw.is_empty() && !self_id.is_empty() {
        raw.push(RawNode {
            node_id: Some(self_id.clone()),
            node_name: Some(self_name.clone()),
            role: role.clone(),
            is_self: Some(true),
            healthy: Some(true),
            latency_ms: None,
        });
        let master = trim(&p.master_node_id);
        for mut peer in p.peers.clone().unwrap_or_default() {
            if !master.is_empty() && trim(&peer.node_id) == master {
                peer.role = Some("master".into());
                peer.healthy = peer.healthy.or(p.master_healthy);
                peer.latency_ms = peer.latency_ms.or(p.master_latency_ms);
            }
            raw.push(peer);
        }
    }
    let mut nodes: Vec<MeshNode> = Vec::new();
    for n in raw {
        let id = trim(&n.node_id);
        if id.is_empty() || nodes.iter().any(|m| m.node_id == id) {
            continue;
        }
        let is_self = n.is_self.unwrap_or(id == self_id);
        let name = Some(trim(&n.node_name)).filter(|s| !s.is_empty()).unwrap_or_else(|| id.clone());
        nodes.push(MeshNode {
            role: role_kind(n.role.as_deref()),
            healthy: if is_self { Some(true) } else { n.healthy },
            latency_ms: n.latency_ms,
            node_id: id,
            node_name: name,
            is_self,
        });
    }
    MeshTopology { node_id: self_id, node_name: self_name, role: role_kind(role.as_deref()), nodes }
}

/// Body of a 200 response, else None.
// ponytail: no chunked decoding; dashboard/server.py answers HTTP/1.0 with Content-Length.
fn http_body(raw: &[u8]) -> Option<String> {
    let text = String::from_utf8_lossy(raw);
    let (head, body) = text.split_once("\r\n\r\n")?;
    (head.split_whitespace().nth(1)? == "200").then(|| body.to_string())
}

/// Plain loopback GET over std TcpStream: no HTTP client crate, never routed through a proxy.
fn http_get(port: u16, path: &str) -> Option<String> {
    let mut stream = TcpStream::connect_timeout(&SocketAddr::from(([127, 0, 0, 1], port)), Duration::from_secs(1)).ok()?;
    stream.set_read_timeout(Some(Duration::from_secs(3))).ok()?;
    write!(stream, "GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAccept: application/json\r\nConnection: close\r\n\r\n").ok()?;
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).ok()?;
    http_body(&raw)
}

fn fetch_topology(port: u16) -> MeshTopology {
    http_get(port, "/api/mesh/nodes")
        .or_else(|| http_get(port, "/api/mesh/status"))
        .map(|body| parse_mesh_nodes(&body))
        .unwrap_or_default()
}

/// `<origin>/` for this machine, `<origin>/mesh-node/<id>/` for a proxied mesh peer, keeping the `#/...` route.
fn target_dashboard_url(origin: &str, viewed: Option<&str>, self_id: Option<&str>, hash: &str) -> String {
    let path = match viewed.map(str::trim).filter(|n| !n.is_empty() && Some(*n) != self_id) {
        Some(node) => {
            let safe: String = node
                .bytes()
                .map(|b| if b.is_ascii_alphanumeric() || b"._-".contains(&b) { (b as char).to_string() } else { format!("%{b:02X}") })
                .collect();
            format!("/mesh-node/{safe}/")
        }
        None => "/".into(),
    };
    let fragment = hash.trim().trim_start_matches('#');
    let origin = origin.trim_end_matches('/');
    if fragment.is_empty() {
        format!("{origin}{path}")
    } else {
        format!("{origin}{path}#{fragment}")
    }
}

/// Remote node id when the path is `/mesh-node/<id>[/...]`, None for this machine.
fn viewed_node_from_url(url: &str, self_id: Option<&str>) -> Option<String> {
    let url = tauri::Url::parse(url).ok()?;
    let mut segments = url.path_segments()?;
    if segments.next()? != "mesh-node" {
        return None;
    }
    segments.next().filter(|id| !id.is_empty() && Some(*id) != self_id).map(String::from)
}

// ---------------------------------------------------------------- background server

#[derive(Default)]
struct Server {
    child: Mutex<Option<Child>>,
    quitting: AtomicBool,
}

struct Shell {
    view: Mutex<(f64, f64)>,
    topology: Mutex<MeshTopology>,
    viewed: Mutex<Option<String>>,
}

/// First directory containing dashboard/server.py: SANTAWORK_ROOT, the executable's ancestors, repo_root, ~/projects/SantaWork.
fn repo_root() -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Some(root) = std::env::var_os("SANTAWORK_ROOT") {
        candidates.push(root.into());
    }
    if let Ok(exe) = std::env::current_exe() {
        candidates.extend(exe.ancestors().map(Path::to_path_buf));
    }
    if !config().repo_root.is_empty() {
        candidates.push(PathBuf::from(&config().repo_root));
    }
    candidates.push(user_home().join("projects").join("SantaWork"));
    candidates.into_iter().find(|c| c.join("dashboard").join("server.py").is_file())
}

fn python(root: &Path) -> PathBuf {
    let venv = if cfg!(target_os = "windows") {
        root.join(".venv").join("Scripts").join("python.exe")
    } else {
        root.join(".venv").join("bin").join("python")
    };
    if venv.is_file() {
        venv
    } else if cfg!(target_os = "windows") {
        "python".into()
    } else {
        "python3".into()
    }
}

fn spawn_server() -> Option<Child> {
    let root = repo_root()?;
    let logs = santawork_home().join("logs");
    let _ = fs::create_dir_all(&logs);
    let log_path = logs.join("desktop-server.log");
    // ponytail: rotated only at (re)spawn time, one backup; a long-lived noisy server can still exceed 1 MB.
    if fs::metadata(&log_path).map(|m| m.len() > LOG_MAX_BYTES).unwrap_or(false) {
        let _ = fs::rename(&log_path, logs.join("desktop-server.log.1"));
    }
    let log = OpenOptions::new().create(true).append(true).open(&log_path).ok()?;
    let mut cmd = Command::new(python(&root));
    cmd.arg(root.join("dashboard").join("server.py"))
        .current_dir(&root)
        .env_remove("SANTACLAUDE_ROOT")
        .env_remove("SANTA_STUDIO_HOST")
        .env_remove("NINEROUTER_URL")
        .env_remove("NINEROUTER_KEY")
        .env("SANTAWORK_HOME", santawork_home())
        .env("SANTAWORK_PORT", port().to_string())
        .env("SANTA_DASHBOARD_PORT", port().to_string())
        .env("SANTAWORK_HOST", &config().host)
        .env("PYTHONUNBUFFERED", "1")
        .stdin(Stdio::null())
        .stdout(log.try_clone().ok()?)
        .stderr(log);
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    cmd.spawn().ok()
}

/// Attach to a server already on the port, otherwise spawn one; respawn on unexpected exit (1s..30s backoff).
fn supervise(app: AppHandle) {
    thread::spawn(move || {
        let mut backoff = 1u64;
        loop {
            let server = app.state::<Server>();
            if server.quitting.load(Ordering::SeqCst) {
                return;
            }
            let crashed = {
                let mut child = server.child.lock().unwrap();
                match child.as_mut().map(|c| c.try_wait()) {
                    Some(Ok(None)) => {
                        if port_open() {
                            backoff = 1;
                        }
                        false
                    }
                    Some(_) => {
                        *child = None;
                        true
                    }
                    None => false,
                }
            };
            if crashed {
                thread::sleep(Duration::from_secs(backoff));
                backoff = (backoff * 2).min(30);
            }
            {
                let mut child = server.child.lock().unwrap();
                if child.is_none() && config().auto_start_server && !server.quitting.load(Ordering::SeqCst) && !port_open() {
                    *child = spawn_server();
                }
            }
            thread::sleep(Duration::from_secs(1));
        }
    });
}

fn kill_child(app: &AppHandle) {
    if let Some(mut child) = app.state::<Server>().child.lock().unwrap().take() {
        let _ = child.kill();
        let _ = child.wait();
    }
}

fn stop_server(app: &AppHandle) {
    app.state::<Server>().quitting.store(true, Ordering::SeqCst);
    kill_child(app);
}

// ---------------------------------------------------------------- window / tray

fn show_main(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.show();
        let _ = window.unminimize();
        let _ = window.set_focus();
    }
}

fn self_id(app: &AppHandle) -> Option<String> {
    Some(app.state::<Shell>().topology.lock().unwrap().node_id.clone()).filter(|id| !id.is_empty())
}

fn navigate(app: &AppHandle, viewed: Option<&str>, hash: &str) {
    let self_id = self_id(app);
    let url = target_dashboard_url(&origin(), viewed, self_id.as_deref(), hash);
    *app.state::<Shell>().viewed.lock().unwrap() = viewed_node_from_url(&url, self_id.as_deref());
    if let (Some(window), Ok(parsed)) = (app.get_webview_window("main"), url.parse()) {
        let _ = window.navigate(parsed);
    }
    show_main(app);
    rebuild_menu(app);
}

fn switch_machine(app: &AppHandle, node: Option<&str>) {
    let hash = app
        .get_webview_window("main")
        .and_then(|w| w.url().ok())
        .and_then(|u| u.fragment().map(|f| format!("#{f}")))
        .unwrap_or_default();
    navigate(app, node, &hash);
}

fn set_view(app: &AppHandle, change: impl FnOnce(&mut (f64, f64))) {
    let (zoom, text) = {
        let shell = app.state::<Shell>();
        let mut view = shell.view.lock().unwrap();
        change(&mut view);
        *view
    };
    save_view(zoom, text);
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.eval(view_script(zoom, text));
    }
    rebuild_menu(app);
}

fn node_label(node: &MeshNode) -> String {
    let tag = if node.is_self {
        "[LOCAL]"
    } else if node.role == "Master" {
        "[MASTER]"
    } else {
        "[PEER]"
    };
    let extra = match (node.is_self, node.healthy, node.latency_ms) {
        (true, ..) => String::new(),
        (_, Some(false), _) => " (offline)".into(),
        (_, _, Some(ms)) => format!(" ({ms:.0} ms)"),
        _ => String::new(),
    };
    format!("{tag} {}{extra}", node.node_name)
}

fn build_menu(app: &AppHandle) -> tauri::Result<Menu<Wry>> {
    let shell = app.state::<Shell>();
    let topology = shell.topology.lock().unwrap().clone();
    let viewed = shell.viewed.lock().unwrap().clone();
    let (zoom, text) = *shell.view.lock().unwrap();
    // `&` is a mnemonic marker in native menus; `&&` renders a literal ampersand.
    let item = |id: &str, label: &str, enabled: bool| MenuItem::with_id(app, id, label.replace('&', "&&"), enabled, None::<&str>);

    let state = if port_open() { "Running" } else { "Starting" };
    let viewing = match &viewed {
        None if topology.node_name.is_empty() => "Viewing: This Machine".to_string(),
        None => format!("Viewing: This Machine ({})", topology.node_name),
        Some(id) => format!("Viewing: {}", topology.nodes.iter().find(|n| &n.node_id == id).map_or(id.as_str(), |n| n.node_name.as_str())),
    };

    let machines = Submenu::new(app, "Machines in Network", true)?;
    for node in &topology.nodes {
        let active = viewed.as_deref() == Some(node.node_id.as_str()) || (node.is_self && viewed.is_none());
        let id = if node.is_self { "node-self".to_string() } else { format!("node:{}", node.node_id) };
        machines.append(&CheckMenuItem::with_id(app, id, node_label(node).replace('&', "&&"), true, active, None::<&str>)?)?;
    }
    if topology.nodes.is_empty() {
        machines.append(&item("none", "No mesh nodes discovered", false)?)?;
    }
    if viewed.is_some() {
        machines.append(&PredefinedMenuItem::separator(app)?)?;
        machines.append(&item("return", "Return to This Machine", true)?)?;
    }

    let jump = Submenu::new(app, "Jump to Section", true)?;
    for (label, tab) in SECTIONS {
        jump.append(&item(&format!("jump:{tab}"), label, true)?)?;
    }

    let view_label = format!("View && Text Size (Zoom {:.0}%, Text {:.0}%)", zoom * 100.0, text * 100.0);
    let view = Submenu::with_items(
        app,
        view_label,
        true,
        &[
            &item("zoom-in", "Zoom In", true)?,
            &item("zoom-out", "Zoom Out", true)?,
            &item("zoom-reset", "Actual Size (100%)", true)?,
            &PredefinedMenuItem::separator(app)?,
            &item("text-larger", "Text Larger", true)?,
            &item("text-smaller", "Text Smaller", true)?,
            &item("text-reset", "Actual Text Size (100%)", true)?,
        ],
    )?;

    Menu::with_items(
        app,
        &[
            &item("status", &format!("SantaWork: {state} (:{})", port()), false)?,
            &item("viewing", &viewing, false)?,
            &item("network", &format!("Network: {}", topology.role), false)?,
            &PredefinedMenuItem::separator(app)?,
            &item("open", "Open Mission Control", true)?,
            &machines,
            &jump,
            &view,
            &PredefinedMenuItem::separator(app)?,
            &item("browser", "Open WebView in Browser", true)?,
            &item("copy", "Copy Mod Connect URL", true)?,
            &item("copy-remote", "Copy Remote / Funnel URL", !config().remote_url.is_empty())?,
            &item("restart", "Restart Background Server", true)?,
            &PredefinedMenuItem::separator(app)?,
            &item("quit", "Quit SantaWork", true)?,
        ],
    )
}

fn rebuild_menu(app: &AppHandle) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if let (Some(tray), Ok(menu)) = (handle.tray_by_id("santawork"), build_menu(&handle)) {
            let _ = tray.set_menu(Some(menu));
        }
    });
}

fn on_menu(app: &AppHandle, id: &str) {
    match id {
        "open" => show_main(app),
        "browser" => {
            let url = app.get_webview_window("main").and_then(|w| w.url().ok()).map(|u| u.to_string()).unwrap_or_else(dashboard_url);
            let _ = app.opener().open_url(url, None::<&str>);
        }
        "copy" => {
            let _ = app.clipboard().write_text(origin());
        }
        "copy-remote" => {
            let _ = app.clipboard().write_text(config().remote_url.clone());
        }
        "restart" => kill_child(app),
        "quit" => {
            stop_server(app);
            app.exit(0);
        }
        "node-self" | "return" => switch_machine(app, None),
        "zoom-in" => set_view(app, |v| v.0 = step(v.0, ZOOM_LEVELS, 1)),
        "zoom-out" => set_view(app, |v| v.0 = step(v.0, ZOOM_LEVELS, -1)),
        "zoom-reset" => set_view(app, |v| v.0 = 1.0),
        "text-larger" => set_view(app, |v| v.1 = step(v.1, TEXT_SCALE_LEVELS, 1)),
        "text-smaller" => set_view(app, |v| v.1 = step(v.1, TEXT_SCALE_LEVELS, -1)),
        "text-reset" => set_view(app, |v| v.1 = 1.0),
        _ => {
            if let Some(node) = id.strip_prefix("node:") {
                switch_machine(app, Some(node));
            } else if let Some(tab) = id.strip_prefix("jump:") {
                let viewed = app.state::<Shell>().viewed.lock().unwrap().clone();
                navigate(app, viewed.as_deref(), &format!("#/{tab}"));
            }
        }
    }
}

fn main() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_clipboard_manager::init())
        .manage(Server::default())
        .manage(Shell {
            view: Mutex::new((config().page_zoom, config().text_scale)),
            topology: Mutex::new(MeshTopology::default()),
            viewed: Mutex::new(None),
        })
        .on_page_load(|webview, payload| {
            if payload.event() == PageLoadEvent::Finished {
                let app = webview.app_handle();
                let shell = app.state::<Shell>();
                *shell.viewed.lock().unwrap() = viewed_node_from_url(payload.url().as_str(), self_id(app).as_deref());
                let (zoom, text) = *shell.view.lock().unwrap();
                let _ = webview.eval(view_script(zoom, text));
            }
        })
        .setup(|app| {
            let handle = app.handle().clone();
            supervise(handle.clone());

            TrayIconBuilder::with_id("santawork")
                .icon(app.default_window_icon().cloned().expect("bundle icon"))
                .tooltip("SantaWork")
                .menu(&build_menu(&handle)?)
                .show_menu_on_left_click(true)
                .on_menu_event(|app, event| on_menu(app, event.id.as_ref()))
                .build(app)?;

            // Mesh topology poll: refreshes status / network / machines every 15s.
            let poller = handle.clone();
            thread::spawn(move || loop {
                let topology = fetch_topology(port());
                *poller.state::<Shell>().topology.lock().unwrap() = topology;
                rebuild_menu(&poller);
                thread::sleep(Duration::from_secs(15));
            });

            // The window may have loaded before the server answered (or on another port): navigate once the port opens.
            thread::spawn(move || {
                for _ in 0..120 {
                    if port_open() {
                        if let (Some(window), Ok(url)) = (handle.get_webview_window("main"), dashboard_url().parse()) {
                            let _ = window.navigate(url);
                        }
                        return;
                    }
                    thread::sleep(Duration::from_millis(500));
                }
            });
            Ok(())
        })
        .on_window_event(|window, event| {
            // Close-to-tray: closing the window hides it; the background server keeps its port.
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide();
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building SantaWork");

    app.run(|app, event| {
        if let RunEvent::Exit = event {
            stop_server(app);
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn no_env(_: &str) -> Option<String> {
        None
    }

    #[test]
    fn config_normalizes_and_env_overrides() {
        let raw = json!({"port": "20001", "host": "", "remote_url": "https://x.ts.net", "auto_start_server": false,
                         "page_zoom": 1.3, "text_scale": "big"});
        let cfg = DesktopConfig::from_json(&raw, no_env);
        assert_eq!((cfg.port, cfg.host.as_str(), cfg.remote_url.as_str()), (20001, DEFAULT_HOST, "https://x.ts.net"));
        assert!(!cfg.auto_start_server);
        assert_eq!((cfg.page_zoom, cfg.text_scale), (1.25, 1.0));

        let defaults = DesktopConfig::from_json(&Value::Null, no_env);
        assert_eq!((defaults.port, defaults.auto_start_server, defaults.page_zoom), (DEFAULT_PORT, true, 1.0));
        assert_eq!(DesktopConfig::from_json(&json!({"port": 70000}), no_env).port, DEFAULT_PORT);

        let env = |k: &str| match k {
            "SANTAWORK_PORT" => Some("20002".to_string()),
            "SANTAWORK_HOST" => Some("0.0.0.0".to_string()),
            _ => None,
        };
        let over = DesktopConfig::from_json(&raw, env);
        assert_eq!((over.port, over.host.as_str()), (20002, "0.0.0.0"));
        let bad = DesktopConfig::from_json(&raw, |k: &str| (k == "SANTAWORK_PORT").then(|| "99999".to_string()));
        assert_eq!(bad.port, 20001);
    }

    #[test]
    fn dashboard_urls() {
        let o = "http://127.0.0.1:19898";
        assert_eq!(target_dashboard_url(o, Some("peer-2"), Some("self-1"), "#/swarm"), "http://127.0.0.1:19898/mesh-node/peer-2/#/swarm");
        assert_eq!(target_dashboard_url(o, Some("self-1"), Some("self-1"), "#/chat"), "http://127.0.0.1:19898/#/chat");
        assert_eq!(target_dashboard_url(o, None, None, ""), "http://127.0.0.1:19898/");
        assert_eq!(target_dashboard_url(o, Some("../x"), None, ""), "http://127.0.0.1:19898/mesh-node/..%2Fx/");
        assert_eq!(viewed_node_from_url("http://127.0.0.1:19898/mesh-node/peer-2/#/swarm", None).as_deref(), Some("peer-2"));
        assert_eq!(viewed_node_from_url("http://127.0.0.1:19898/mesh-node/self-1/", Some("self-1")), None);
        assert_eq!(viewed_node_from_url("http://127.0.0.1:19898/#/swarm", None), None);
    }

    #[test]
    fn mesh_nodes_and_status_fallback() {
        let nodes = parse_mesh_nodes(
            r#"{"node_id":"self-1","node_name":"Local","role":"peer","nodes":[
                {"node_id":"self-1","node_name":"Local","role":"peer","is_self":true,"healthy":true},
                {"node_id":"peer-2","node_name":"Studio","role":"master","is_self":false,"healthy":true,"latency_ms":12.4},
                {"node_id":"peer-3","node_name":null,"role":"peer","healthy":false}]}"#,
        );
        assert_eq!((nodes.node_id.as_str(), nodes.role), ("self-1", "Peer"));
        let summary: Vec<_> = nodes.nodes.iter().map(|n| (n.node_id.as_str(), n.role, n.is_self, n.healthy, n.latency_ms)).collect();
        assert_eq!(
            summary,
            vec![("self-1", "Peer", true, Some(true), None), ("peer-2", "Master", false, Some(true), Some(12.4)), ("peer-3", "Peer", false, Some(false), None)]
        );
        assert_eq!(node_label(&nodes.nodes[1]), "[MASTER] Studio (12 ms)");
        assert_eq!(node_label(&nodes.nodes[2]), "[PEER] peer-3 (offline)");

        let status = parse_mesh_nodes(r#"{"node_id":"a","mode":"peer","master_node_id":"m","master_latency_ms":5,"peers":[{"node_id":"m"}]}"#);
        let summary: Vec<_> = status.nodes.iter().map(|n| (n.node_id.as_str(), n.role, n.is_self, n.latency_ms)).collect();
        assert_eq!(summary, vec![("a", "Peer", true, None), ("m", "Master", false, Some(5.0))]);
        assert_eq!(parse_mesh_nodes("not json"), MeshTopology::default());

        assert_eq!(http_body(b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n{\"ok\":1}").as_deref(), Some("{\"ok\":1}"));
        assert_eq!(http_body(b"HTTP/1.0 404 Not Found\r\n\r\n{}"), None);
    }

    #[test]
    fn zoom_and_text_stops() {
        assert_eq!(step(1.0, ZOOM_LEVELS, 1), 1.1);
        assert_eq!(step(1.0, ZOOM_LEVELS, -1), 0.9);
        assert_eq!(step(2.0, ZOOM_LEVELS, 1), 2.0);
        assert_eq!(step(0.5, ZOOM_LEVELS, -1), 0.5);
        assert_eq!(step(1.0, TEXT_SCALE_LEVELS, 1), 1.1);
        assert_eq!(step(0.75, TEXT_SCALE_LEVELS, -1), 0.75);
        assert_eq!(normalized(0.68, ZOOM_LEVELS), 0.67);
        assert_eq!(normalized(f64::NAN, ZOOM_LEVELS), 1.0);
        assert_eq!(normalized(3.0, TEXT_SCALE_LEVELS), 1.0);
        let js = view_script(1.25, 1.1);
        assert!(js.contains("(1.25,1.1,[0.5, 0.67") && js.contains("d.style.zoom") && !js.contains("__ARGS__"));
    }
}
