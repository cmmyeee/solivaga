mod bridge;
mod sidecar;
mod updater;

use bridge::DesktopActions;
use sidecar::{append_desktop_log, DesktopPaths, SidecarManager};
use std::sync::atomic::AtomicBool;
use std::sync::{Arc, Mutex};
use tauri::image::Image;
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, WindowEvent};
use uuid::Uuid;

fn focus_main_window(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.unminimize();
        let _ = win.show();
        let _ = win.set_focus();
    }
}

fn show_notice(title: &str, msg: &str) {
    rfd::MessageDialog::new()
        .set_title(title)
        .set_description(msg)
        .set_level(rfd::MessageLevel::Info)
        .show();
}

fn show_error(title: &str, msg: &str) {
    rfd::MessageDialog::new()
        .set_title(title)
        .set_description(msg)
        .set_level(rfd::MessageLevel::Error)
        .show();
}

fn update_splash(app: &AppHandle, status: &str, err: Option<&str>) {
    if let Some(win) = app.get_webview_window("main") {
        let s_json = serde_json::to_string(status).unwrap_or_else(|_| "\"\"".into());
        let e_json = match err {
            Some(e) => serde_json::to_string(e).unwrap_or_else(|_| "\"\"".into()),
            None => "null".to_string(),
        };
        let _ = win.eval(&format!("window.__sfSplash && window.__sfSplash({s_json}, {e_json});"));
    }
}

fn read_close_behavior(data_dir: &std::path::Path) -> String {
    let p = data_dir.join("desktop_settings.json");
    std::fs::read_to_string(p)
        .ok()
        .and_then(|s| serde_json::from_str::<serde_json::Value>(&s).ok())
        .and_then(|v| v.get("close_behavior").and_then(|x| x.as_str()).map(|s| s.trim().to_ascii_lowercase()))
        .filter(|s| matches!(s.as_str(), "ask" | "minimize" | "quit"))
        .unwrap_or_else(|| "ask".to_string())
}

pub fn run() {
    let paths = DesktopPaths::discover();
    let ctl_token = format!("{}{}", Uuid::new_v4().simple(), Uuid::new_v4().simple());
    let actions_slot: Arc<Mutex<Option<DesktopActions>>> = Arc::new(Mutex::new(None));
    let ctl_url = bridge::spawn_control_bridge(ctl_token.clone(), actions_slot.clone())
        .unwrap_or_else(|_| String::new());
    let sidecar = SidecarManager::new(paths.clone(), ctl_url.clone(), ctl_token.clone());

    // Optional smoke-test hook: write bridge connection info into user_data/logs/.bridge_info.json
    // ONLY when explicitly requested via SOULFLOW_WRITE_BRIDGE_INFO=1.
    if std::env::var("SOULFLOW_WRITE_BRIDGE_INFO").as_deref() == Ok("1") && !ctl_url.is_empty() {
        let _ = std::fs::create_dir_all(paths.data_dir.join("logs"));
        let _ = std::fs::write(
            paths.data_dir.join("logs").join(".bridge_info.json"),
            serde_json::json!({ "url": ctl_url, "token": ctl_token }).to_string(),
        );
    }

    let sidecar_for_setup = sidecar.clone();
    let sidecar_for_exit = sidecar.clone();
    let actions_slot_setup = actions_slot.clone();

    let mut builder = tauri::Builder::default();
    if std::env::var("SOULFLOW_SKIP_SINGLE_INSTANCE").as_deref() != Ok("1") {
        builder = builder.plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            focus_main_window(app);
        }));
    }

    let app = builder
        .setup(move |app| {
            let handle = app.handle().clone();
            let actions = DesktopActions {
                app: handle.clone(),
                sidecar: sidecar_for_setup.clone(),
                op_lock: Arc::new(Mutex::new(())),
                op_in_progress: Arc::new(AtomicBool::new(false)),
                quitting: Arc::new(AtomicBool::new(false)),
            };
            *actions_slot_setup.lock().unwrap() = Some(actions.clone());

            // Build native Windows system tray menu
            let item_open = MenuItem::with_id(app, "open", "打开控制台", true, None::<&str>)?;
            let item_speak = MenuItem::with_id(app, "toggle_speak", "暂停 / 恢复发言", true, None::<&str>)?;
            let sep1 = PredefinedMenuItem::separator(app)?;
            let item_upd_local =
                MenuItem::with_id(app, "update_local", "从更新包热更新 (.zip)...", true, None::<&str>)?;
            let item_upd_remote =
                MenuItem::with_id(app, "update_remote", "检查在线更新", true, None::<&str>)?;
            let item_rollback =
                MenuItem::with_id(app, "rollback", "回滚到上一版本", true, None::<&str>)?;
            let sep2 = PredefinedMenuItem::separator(app)?;
            let item_data =
                MenuItem::with_id(app, "open_data", "打开用户数据目录 (user_data)", true, None::<&str>)?;
            let item_logs = MenuItem::with_id(app, "open_logs", "查看运行日志", true, None::<&str>)?;
            let item_restart =
                MenuItem::with_id(app, "restart_backend", "重启后端服务", true, None::<&str>)?;
            let sep3 = PredefinedMenuItem::separator(app)?;
            let item_quit =
                MenuItem::with_id(app, "quit", "彻底退出（停止后端与 QQ 引擎）", true, None::<&str>)?;

            let tray_menu = Menu::with_items(
                app,
                &[
                    &item_open,
                    &item_speak,
                    &sep1,
                    &item_upd_local,
                    &item_upd_remote,
                    &item_rollback,
                    &sep2,
                    &item_data,
                    &item_logs,
                    &item_restart,
                    &sep3,
                    &item_quit,
                ],
            )?;

            let tray_icon = Image::from_bytes(include_bytes!("../icons/tray.png"))
                .expect("valid embedded tray icon");
            let actions_menu = actions.clone();
            let _tray = TrayIconBuilder::with_id("soulflow-tray")
                .icon(tray_icon)
                .tooltip("SoulFlow")
                .menu(&tray_menu)
                .show_menu_on_left_click(false)
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        focus_main_window(tray.app_handle());
                    }
                })
                .on_menu_event(move |app_handle, event| {
                    let id = event.id.as_ref().to_string();
                    let act = actions_menu.clone();
                    match id.as_str() {
                        "open" => focus_main_window(app_handle),
                        "toggle_speak" => {
                            std::thread::spawn(move || match act.sidecar.toggle_speaking() {
                                Ok(now_paused) => {
                                    let msg = if now_paused {
                                        "已暂停对外发言（仍可看消息和控制台直聊）"
                                    } else {
                                        "已恢复正常发言"
                                    };
                                    show_notice("SoulFlow 发言状态", msg);
                                }
                                Err(e) => show_error("操作失败", &e),
                            });
                        }
                        "update_local" => {
                            std::thread::spawn(move || match act.pick_and_apply_local_zip(None) {
                                Ok(v) => {
                                    if !v.get("cancelled").and_then(|x| x.as_bool()).unwrap_or(false) {
                                        let m = v
                                            .get("message")
                                            .and_then(|x| x.as_str())
                                            .unwrap_or("热更新完成");
                                        show_notice("SoulFlow 热更新完成", m);
                                    }
                                }
                                Err(e) => show_error("SoulFlow 热更新失败", &e),
                            });
                        }
                        "update_remote" => {
                            std::thread::spawn(move || match act.check_and_apply_remote_update(None) {
                                Ok(v) => {
                                    let m = v
                                        .get("message")
                                        .and_then(|x| x.as_str())
                                        .unwrap_or("检查更新完成");
                                    show_notice("SoulFlow 在线更新", m);
                                }
                                Err(e) => show_error("SoulFlow 在线更新", &e),
                            });
                        }
                        "rollback" => {
                            std::thread::spawn(move || match act.rollback_version() {
                                Ok(v) => {
                                    let m = v
                                        .get("message")
                                        .and_then(|x| x.as_str())
                                        .unwrap_or("已回滚到上一版本");
                                    show_notice("SoulFlow 版本回滚", m);
                                }
                                Err(e) => show_error("SoulFlow 版本回滚", &e),
                            });
                        }
                        "open_data" => {
                            let _ = act.open_folder(&act.sidecar.paths.data_dir);
                        }
                        "open_logs" => {
                            let _ = act.open_folder(&act.sidecar.paths.data_dir.join("logs"));
                        }
                        "restart_backend" => {
                            std::thread::spawn(move || match act.restart_backend() {
                                Ok(v) => {
                                    let m = v
                                        .get("message")
                                        .and_then(|x| x.as_str())
                                        .unwrap_or("后端已重启");
                                    show_notice("SoulFlow 后端重启", m);
                                }
                                Err(e) => show_error("后端重启失败", &e),
                            });
                        }
                        "quit" => {
                            let app_q = app_handle.clone();
                            std::thread::spawn(move || {
                                act.wait_op_and_quit(true);
                                app_q.exit(0);
                            });
                        }
                        _ => {}
                    }
                })
                .build(app)?;

            // Respect user's close_behavior setting (default: ask via themed in-app close dialog)
            if let Some(win) = app.get_webview_window("main") {
                let win_clone = win.clone();
                let close_actions = actions.clone();
                win.on_window_event(move |event| {
                    if let WindowEvent::CloseRequested { api, .. } = event {
                        api.prevent_close();
                        let behavior = read_close_behavior(&close_actions.sidecar.paths.data_dir);
                        let is_webui_loaded = win_clone
                            .url()
                            .map(|u| u.as_str().starts_with("http://127.0.0.1:"))
                            .unwrap_or(false);
                        match behavior.as_str() {
                            "minimize" => {
                                let _ = win_clone.hide();
                            }
                            "quit" => {
                                let act_q = close_actions.clone();
                                std::thread::spawn(move || {
                                    act_q.wait_op_and_quit(true);
                                    act_q.app.exit(0);
                                });
                            }
                            _ => {
                                if is_webui_loaded {
                                    let _ = win_clone.eval(
                                        "window.__sfOpenCloseDialog && window.__sfOpenCloseDialog();",
                                    );
                                } else {
                                    let act_q = close_actions.clone();
                                    std::thread::spawn(move || {
                                        act_q.wait_op_and_quit(true);
                                        act_q.app.exit(0);
                                    });
                                }
                            }
                        }
                    }
                });
            }

            // Boot Python sidecar on background thread and transition WebView2 once healthy
            let boot_actions = actions.clone();
            std::thread::spawn(move || {
                update_splash(&boot_actions.app, "正在启动本地主脑与记忆引擎...", None);
                match boot_actions.sidecar.boot_with_auto_rollback() {
                    Ok((ver, port)) => {
                        let url = format!("http://127.0.0.1:{port}/");
                        append_desktop_log(
                            &boot_actions.sidecar.paths.data_dir,
                            &format!("Navigating main window to {url} (v{ver})"),
                        );
                        boot_actions.navigate_main(&url);
                    }
                    Err(e) => {
                        append_desktop_log(
                            &boot_actions.sidecar.paths.data_dir,
                            &format!("Fatal boot error: {e}"),
                        );
                        update_splash(&boot_actions.app, "启动失败，请检查运行日志", Some(&e));
                    }
                }
            });

            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error building SoulFlow desktop shell");

    app.run(move |_app_handle, event| {
        if let tauri::RunEvent::Exit = event {
            sidecar_for_exit.stop_graceful(true);
        }
    });
}
