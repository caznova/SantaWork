#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
//! SantaWork Tauri v2 shell for Windows (.msi/.exe) and Linux (.AppImage/.deb).
//! Supervises dashboard/server.py in the background, shows Mission Control in the main window,
//! and keeps running in the system tray when the window is closed. Only tray "Quit SantaWork" exits.

use std::fs::{self, OpenOptions};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::thread;
use std::time::Duration;

use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::TrayIconBuilder;
use tauri::{AppHandle, Manager, RunEvent, WindowEvent};
use tauri_plugin_clipboard_manager::ClipboardExt;
use tauri_plugin_opener::OpenerExt;

const DEFAULT_PORT: u16 = 19898;
#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Default)]
struct Server {
    child: Mutex<Option<Child>>,
    quitting: AtomicBool,
}

// ponytail: SANTAWORK_PORT or 19898 only; read ~/.santawork/desktop.json here (serde_json) if users change the port.
fn port() -> u16 {
    std::env::var("SANTAWORK_PORT").ok().and_then(|p| p.parse().ok()).filter(|p| *p > 0).unwrap_or(DEFAULT_PORT)
}

fn dashboard_url() -> String {
    format!("http://127.0.0.1:{}/", port())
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

/// First directory containing dashboard/server.py: SANTAWORK_ROOT, the executable's ancestors, ~/projects/SantaWork.
fn repo_root() -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Some(root) = std::env::var_os("SANTAWORK_ROOT") {
        candidates.push(root.into());
    }
    if let Ok(exe) = std::env::current_exe() {
        candidates.extend(exe.ancestors().map(Path::to_path_buf));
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
    // ponytail: append-only log; the Python shell rotates at 1MB, add rotation here if it grows.
    let log = OpenOptions::new().create(true).append(true).open(logs.join("desktop-server.log")).ok()?;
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
                if child.is_none() && !server.quitting.load(Ordering::SeqCst) && !port_open() {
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

fn show_main(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.show();
        let _ = window.unminimize();
        let _ = window.set_focus();
    }
}

fn main() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_clipboard_manager::init())
        .manage(Server::default())
        .setup(|app| {
            let handle = app.handle().clone();
            supervise(handle.clone());

            let open = MenuItem::with_id(app, "open", "Open Mission Control", true, None::<&str>)?;
            let browser = MenuItem::with_id(app, "browser", "Open WebView in Browser", true, None::<&str>)?;
            let copy = MenuItem::with_id(app, "copy", "Copy Mod Connect URL", true, None::<&str>)?;
            let restart = MenuItem::with_id(app, "restart", "Restart Background Server", true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "Quit SantaWork", true, None::<&str>)?;
            let separator = PredefinedMenuItem::separator(app)?;
            let menu = Menu::with_items(app, &[&open, &browser, &copy, &restart, &separator, &quit])?;

            TrayIconBuilder::with_id("santawork")
                .icon(app.default_window_icon().cloned().expect("bundle icon"))
                .tooltip("SantaWork")
                .menu(&menu)
                .show_menu_on_left_click(true)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "open" => show_main(app),
                    "browser" => {
                        let _ = app.opener().open_url(dashboard_url(), None::<&str>);
                    }
                    "copy" => {
                        let _ = app.clipboard().write_text(format!("http://127.0.0.1:{}", port()));
                    }
                    "restart" => kill_child(app),
                    "quit" => {
                        stop_server(app);
                        app.exit(0);
                    }
                    _ => {}
                })
                .build(app)?;

            // The window may have loaded before the server answered: navigate once the port opens.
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
