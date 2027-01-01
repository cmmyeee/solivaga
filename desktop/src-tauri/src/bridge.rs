use crate::sidecar::{append_desktop_log, SidecarManager};
use crate::updater::{self, VersionMeta};
use serde_json::{json, Value};
use std::fs;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tauri::{AppHandle, Manager};

const MAX_HEADER_LINES: usize = 64;
const MAX_LINE_BYTES: usize = 8192;

pub struct OpBusyGuard {
    flag: Arc<AtomicBool>,
}

impl Drop for OpBusyGuard {
    fn drop(&mut self) {
        self.flag.store(false, Ordering::Release);
    }
}

#[derive(Clone)]
pub struct DesktopActions {
    pub app: AppHandle,
    pub sidecar: SidecarManager,
    pub op_lock: Arc<Mutex<()>>,
    pub op_in_progress: Arc<AtomicBool>,
    pub quitting: Arc<AtomicBool>,
}

pub const DEFAULT_UPDATE_MANIFEST_URL: &str =
    "https://github.com/cmmyeee/solivaga/releases/latest/download/manifest.json";

impl DesktopActions {
    pub fn wait_op_and_quit(&self, stop_anchor: bool) {
        self.quitting.store(true, Ordering::Release);
        let deadline = std::time::Instant::now() + Duration::from_secs(20);
        while self.op_in_progress.load(Ordering::Acquire) && std::time::Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(100));
        }
        self.sidecar.stop_graceful(stop_anchor);
    }
}

fn explicit_override_allowed() -> bool {
    std::env::var("SOULFLOW_ALLOW_EXPLICIT_UPDATE_PATH").as_deref() == Ok("1")
}

fn notify_async_error(title: &str, msg: &str) {
    if std::env::var("SOULFLOW_NO_DIALOGS").as_deref() == Ok("1") {
        return;
    }
    rfd::MessageDialog::new()
        .set_title(title)
        .set_description(msg)
        .set_level(rfd::MessageLevel::Error)
        .show();
}

fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff: u8 = 0;
    for (x, y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

fn read_bounded_line<R: BufRead>(reader: &mut R, max_len: usize) -> std::io::Result<Option<String>> {
    let mut buf = Vec::with_capacity(128);
    loop {
        let available = reader.fill_buf()?;
        if available.is_empty() {
            if buf.is_empty() {
                return Ok(None);
            }
            return Ok(Some(String::from_utf8_lossy(&buf).into_owned()));
        }
        if let Some(pos) = available.iter().position(|&b| b == b'\n') {
            let take = pos + 1;
            if buf.len() + take > max_len {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::InvalidData,
                    "header line too long",
                ));
            }
            buf.extend_from_slice(&available[..take]);
            reader.consume(take);
            return Ok(Some(String::from_utf8_lossy(&buf).into_owned()));
        }
        let len = available.len();
        if buf.len() + len > max_len {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "header line too long",
            ));
        }
        buf.extend_from_slice(available);
        reader.consume(len);
    }
}

impl DesktopActions {
    pub fn try_begin_op(&self) -> Result<OpBusyGuard, String> {
        if self.quitting.load(Ordering::Acquire) {
            return Err("软件正在退出，已拒绝新的维护操作".to_string());
        }
        if self
            .op_in_progress
            .compare_exchange(false, true, Ordering::Acquire, Ordering::Relaxed)
            .is_err()
        {
            return Err("已有升级、回滚或重启操作正在进行中，请稍候".to_string());
        }
        Ok(OpBusyGuard {
            flag: self.op_in_progress.clone(),
        })
    }

    pub fn open_folder(&self, path: &Path) -> Result<Value, String> {
        fs::create_dir_all(path).map_err(|e| format!("创建目录失败: {e}"))?;
        #[cfg(windows)]
        {
            Command::new("explorer.exe")
                .arg(path)
                .spawn()
                .map_err(|e| format!("打开资源管理器失败: {e}"))?;
        }
        Ok(json!({ "ok": true, "message": format!("已打开目录: {}", path.display()) }))
    }

    pub fn navigate_main(&self, url: &str) {
        if let Some(win) = self.app.get_webview_window("main") {
            if let Ok(parsed) = tauri::Url::parse(url) {
                let _ = win.navigate(parsed);
            }
        }
    }

    fn restart_backend_locked(&self) -> Result<Value, String> {
        let _guard = self.op_lock.lock().unwrap();
        let (ver, _old_port, code_dir) = self.sidecar.current_info();
        self.sidecar.stop_graceful(false);
        let new_port = self.sidecar.start_slot(&ver, &code_dir)?;
        let url = format!("http://127.0.0.1:{new_port}/");
        self.navigate_main(&url);
        Ok(json!({
            "ok": true,
            "reloading": true,
            "version": ver,
            "port": new_port,
            "message": format!("后端 v{ver} 已重启（端口 {new_port}）")
        }))
    }

    pub fn restart_backend(&self) -> Result<Value, String> {
        let _busy = self.try_begin_op()?;
        self.restart_backend_locked()
    }

    pub fn stage_local_zip(
        &self,
        zip_path: &Path,
        expected_sha256: Option<&str>,
    ) -> Result<(VersionMeta, PathBuf), String> {
        updater::extract_and_stage_zip(&self.sidecar.paths.app_root, zip_path, expected_sha256)
    }

    /// Commits a staged extraction directory into `versions/v{ver}` AFTER stopping the old sidecar,
    /// performs ACID SQLite backup, flips `current.json`, starts the new sidecar, and restores
    /// even a same-version backup directory automatically if health check fails.
    fn activate_staged_slot_locked(&self, meta: VersionMeta, staging_dir: PathBuf) -> Result<Value, String> {
        let _guard = self.op_lock.lock().unwrap();
        let app_root = &self.sidecar.paths.app_root;
        let data_dir = &self.sidecar.paths.data_dir;
        let python_exe = &self.sidecar.paths.python_exe;

        let (old_ver, _old_port, old_code_dir) = self.sidecar.current_info();
        let prior_previous = updater::read_slot_state(app_root).and_then(|s| s.previous);

        // 1. Graceful sidecar stop WITHOUT stopping QQ Anchor so QQ stays online during upgrade!
        self.sidecar.stop_graceful(false);

        // 2. ACID SQLite backup before touching code slots (old_code_dir is still intact here!)
        let backup_path = match updater::backup_sqlite_db(python_exe, &old_code_dir, data_dir, &meta.version) {
            Ok(p) => p,
            Err(e) => {
                let _ = fs::remove_dir_all(&staging_dir);
                let _ = self.sidecar.start_slot(&old_ver, &old_code_dir);
                return Err(e);
            }
        };

        // 3. Commit staged dir -> versions/v{ver} now that sidecar file handles are released!
        let (new_code_dir, replaced_backup) =
            match updater::commit_staged_dir(app_root, &meta.version, &staging_dir) {
                Ok(pair) => pair,
                Err(e) => {
                    let _ = self.sidecar.start_slot(&old_ver, &old_code_dir);
                    return Err(e);
                }
            };

        append_desktop_log(
            data_dir,
            &format!(
                "Hot-updating v{} -> v{} (backup={:?})",
                old_ver, meta.version, backup_path
            ),
        );

        let prev_opt = if old_ver != meta.version && old_ver != "dev" {
            Some(old_ver.clone())
        } else {
            prior_previous.clone()
        };
        if let Err(e) = updater::write_slot_state(
            app_root,
            &updater::SlotState {
                active: meta.version.clone(),
                previous: prev_opt.clone(),
                updated_at: updater::now_unix(),
                last_error: None,
            },
        ) {
            updater::restore_replaced_dir(&new_code_dir, replaced_backup);
            let _ = self.sidecar.start_slot(&old_ver, &old_code_dir);
            return Err(e);
        }

        match self.sidecar.start_slot(&meta.version, &new_code_dir) {
            Ok(port) => {
                if let Some(old_replaced) = replaced_backup {
                    let _ = fs::remove_dir_all(old_replaced);
                }
                let url = format!("http://127.0.0.1:{port}/");
                self.navigate_main(&url);
                Ok(json!({
                    "ok": true,
                    "reloading": true,
                    "version": meta.version,
                    "previous": prev_opt,
                    "backup": backup_path.map(|p| p.display().to_string()),
                    "message": format!("已热更新到 v{}（数据库已自动备份）", meta.version)
                }))
            }
            Err(boot_err) => {
                updater::restore_replaced_dir(&new_code_dir, replaced_backup);
                let _ = updater::write_slot_state(
                    app_root,
                    &updater::SlotState {
                        active: old_ver.clone(),
                        previous: prior_previous.filter(|p| p != &old_ver),
                        updated_at: updater::now_unix(),
                        last_error: Some(format!("新版本 v{} 启动自检失败：{boot_err}", meta.version)),
                    },
                );
                let recovery_msg = match self.sidecar.start_slot(&old_ver, &old_code_dir) {
                    Ok(_) => {
                        let url = self.sidecar.current_url();
                        self.navigate_main(&url);
                        format!("已自动回滚到 v{old_ver}")
                    }
                    Err(rb_start_err) => format!(
                        "尝试自动回滚到 v{old_ver} 但重启旧版本也失败：{rb_start_err}"
                    ),
                };
                let err_summary = format!(
                    "新版本 v{} 启动自检失败，{recovery_msg}：{}",
                    meta.version, boot_err
                );
                append_desktop_log(data_dir, &err_summary);
                Err(err_summary)
            }
        }
    }

    pub fn pick_local_zip_path(&self, explicit_path: Option<&str>) -> Option<PathBuf> {
        if let Some(p) = explicit_path.map(str::trim).filter(|s| !s.is_empty()) {
            Some(PathBuf::from(p))
        } else {
            rfd::FileDialog::new()
                .set_title("选择 SoulFlow 热更新包 (.zip)")
                .add_filter("SoulFlow 更新包", &["zip"])
                .pick_file()
        }
    }

    pub fn pick_and_apply_local_zip(&self, explicit_path: Option<&str>) -> Result<Value, String> {
        let _busy = self.try_begin_op()?;
        let Some(zip_path) = self.pick_local_zip_path(explicit_path) else {
            return Ok(json!({ "ok": true, "cancelled": true, "message": "已取消选择更新包" }));
        };
        let (meta, staging_dir) = self.stage_local_zip(&zip_path, None)?;
        self.activate_staged_slot_locked(meta, staging_dir)
    }

    pub fn fetch_and_stage_remote_update(
        &self,
        override_url: Option<&str>,
    ) -> Result<Option<(VersionMeta, PathBuf)>, String> {
        let manifest_url = override_url
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .or_else(|| {
                let p = self.sidecar.paths.data_dir.join("desktop_settings.json");
                let txt = fs::read_to_string(p).ok()?;
                let v: Value = serde_json::from_str(&txt).ok()?;
                v.get("update_manifest_url")
                    .and_then(Value::as_str)
                    .map(|s| s.trim().to_string())
                    .filter(|s| !s.is_empty())
            })
            .unwrap_or_else(|| DEFAULT_UPDATE_MANIFEST_URL.to_string());

        let proxy_hint = updater::describe_proxy_for_url(&manifest_url);
        append_desktop_log(
            &self.sidecar.paths.data_dir,
            &format!("Checking remote update manifest (url={manifest_url}, proxy={proxy_hint})"),
        );
        let manifest = updater::fetch_remote_manifest(&manifest_url)?;
        if !updater::version_is_safe(&manifest.version) {
            return Err(format!("更新清单版本号非法：{}", manifest.version));
        }
        let (cur_ver, _, _) = self.sidecar.current_info();
        append_desktop_log(
            &self.sidecar.paths.data_dir,
            &format!(
                "Remote manifest resolved: latest=v{}, current=v{}",
                manifest.version, cur_ver
            ),
        );
        if updater::compare_semver(&manifest.version, &cur_ver) != std::cmp::Ordering::Greater {
            return Ok(None);
        }

        let tmp_zip = self
            .sidecar
            .paths
            .data_dir
            .join("backups")
            .join(format!("download_v{}_{}.zip", manifest.version, updater::now_unix()));
        let pkg_proxy = updater::describe_proxy_for_url(&manifest.package_url);
        append_desktop_log(
            &self.sidecar.paths.data_dir,
            &format!("Downloading remote update v{} (proxy={pkg_proxy})", manifest.version),
        );
        updater::download_remote_package(&manifest.package_url, &tmp_zip)?;
        let staged = self.stage_local_zip(&tmp_zip, Some(&manifest.sha256));
        let _ = fs::remove_file(&tmp_zip);
        match staged {
            Ok((meta, staging_dir)) => {
                let m_ver = manifest.version.trim().trim_start_matches('v');
                let z_ver = meta.version.trim().trim_start_matches('v');
                if m_ver != z_ver {
                    let _ = fs::remove_dir_all(&staging_dir);
                    return Err(format!(
                        "更新包版本不一致：manifest 声称 v{m_ver}，但包内 version.json 为 v{z_ver}"
                    ));
                }
                Ok(Some((meta, staging_dir)))
            }
            Err(e) => Err(e),
        }
    }

    pub fn check_and_apply_remote_update(&self, override_url: Option<&str>) -> Result<Value, String> {
        let _busy = self.try_begin_op()?;
        let (cur_ver, _, _) = self.sidecar.current_info();
        match self.fetch_and_stage_remote_update(override_url)? {
            None => Ok(json!({
                "ok": true,
                "up_to_date": true,
                "version": cur_ver,
                "message": format!("当前已是最新版本 v{cur_ver}")
            })),
            Some((meta, staging_dir)) => self.activate_staged_slot_locked(meta, staging_dir),
        }
    }

    pub fn validate_rollback_target(&self) -> Result<(String, PathBuf, String), String> {
        let app_root = &self.sidecar.paths.app_root;
        let st = updater::read_slot_state(app_root)
            .ok_or_else(|| "未找到版本状态文件 current.json".to_string())?;
        let prev = st
            .previous
            .filter(|s| !s.is_empty() && s != &st.active)
            .ok_or_else(|| "当前没有可回滚的上一版本槽位".to_string())?;
        let prev_dir = updater::slot_dir(app_root, &prev);
        if !prev_dir.join("app").join("desktop_entry.py").is_file() {
            return Err(format!("上一版本目录不存在或不完整: {}", prev_dir.display()));
        }
        Ok((prev, prev_dir, st.active))
    }

    fn execute_rollback_locked(
        &self,
        prev: String,
        prev_dir: PathBuf,
        cur_active: String,
    ) -> Result<Value, String> {
        let _guard = self.op_lock.lock().unwrap();
        let app_root = &self.sidecar.paths.app_root;
        let data_dir = &self.sidecar.paths.data_dir;
        let python_exe = &self.sidecar.paths.python_exe;

        let (_, _, old_code_dir) = self.sidecar.current_info();
        self.sidecar.stop_graceful(false);
        let _ = updater::backup_sqlite_db(python_exe, &old_code_dir, data_dir, &format!("rollback_{prev}"));

        updater::write_slot_state(
            app_root,
            &updater::SlotState {
                active: prev.clone(),
                previous: Some(cur_active.clone()),
                updated_at: updater::now_unix(),
                last_error: None,
            },
        )?;
        match self.sidecar.start_slot(&prev, &prev_dir) {
            Ok(port) => {
                let url = format!("http://127.0.0.1:{port}/");
                self.navigate_main(&url);
                Ok(json!({
                    "ok": true,
                    "reloading": true,
                    "version": prev,
                    "port": port,
                    "message": format!("已回滚并切换到 v{prev}")
                }))
            }
            Err(rb_err) => {
                // 回滚目标启动失败时立刻恢复到原槽位，避免服务停在坏槽上
                let _ = updater::write_slot_state(
                    app_root,
                    &updater::SlotState {
                        active: cur_active.clone(),
                        previous: Some(prev.clone()),
                        updated_at: updater::now_unix(),
                        last_error: Some(format!("回滚 v{prev} 失败: {rb_err}")),
                    },
                );
                let recover_note = match self.sidecar.start_slot(&cur_active, &old_code_dir) {
                    Ok(port) => {
                        let url = format!("http://127.0.0.1:{port}/");
                        self.navigate_main(&url);
                        format!("已恢复到 v{cur_active}")
                    }
                    Err(restore_err) => {
                        format!("尝试恢复 v{cur_active} 也失败：{restore_err}")
                    }
                };
                Err(format!("回滚到 v{prev} 失败，{recover_note}: {rb_err}"))
            }
        }
    }

    pub fn rollback_version(&self) -> Result<Value, String> {
        let _busy = self.try_begin_op()?;
        let (prev, prev_dir, cur_active) = self.validate_rollback_target()?;
        self.execute_rollback_locked(prev, prev_dir, cur_active)
    }
}

pub fn spawn_control_bridge(
    token: String,
    actions_slot: Arc<Mutex<Option<DesktopActions>>>,
) -> Result<String, String> {
    let listener =
        TcpListener::bind(("127.0.0.1", 0)).map_err(|e| format!("绑定桌面控制桥端口失败: {e}"))?;
    let port = listener
        .local_addr()
        .map_err(|e| format!("获取控制桥地址失败: {e}"))?
        .port();
    let url = format!("http://127.0.0.1:{port}");

    std::thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            let tok = token.clone();
            let slot = actions_slot.clone();
            std::thread::spawn(move || {
                handle_conn(stream, &tok, &slot);
            });
        }
    });

    Ok(url)
}

fn write_http_json(stream: &mut TcpStream, status: u16, body: &Value) {
    let status_text = match status {
        200 => "OK",
        400 => "Bad Request",
        401 => "Unauthorized",
        404 => "Not Found",
        409 => "Conflict",
        _ => "Internal Server Error",
    };
    let payload = body.to_string();
    let resp = format!(
        "HTTP/1.1 {status} {status_text}\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
        payload.len(),
        payload
    );
    let _ = stream.write_all(resp.as_bytes());
    let _ = stream.flush();
}

fn handle_conn(
    mut stream: TcpStream,
    expected_token: &str,
    actions_slot: &Arc<Mutex<Option<DesktopActions>>>,
) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(10)));

    let mut reader = BufReader::new(match stream.try_clone() {
        Ok(s) => s,
        Err(_) => return,
    });
    let request_line = match read_bounded_line(&mut reader, MAX_LINE_BYTES) {
        Ok(Some(l)) => l,
        _ => return,
    };
    let parts: Vec<&str> = request_line.split_whitespace().collect();
    if parts.len() < 2 {
        return;
    }
    let path = parts[1].split('?').next().unwrap_or("");

    let mut content_len: usize = 0;
    let mut supplied_tok = String::new();
    for _ in 0..MAX_HEADER_LINES {
        let line = match read_bounded_line(&mut reader, MAX_LINE_BYTES) {
            Ok(Some(l)) => l,
            _ => break,
        };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            break;
        }
        if let Some((k, v)) = trimmed.split_once(':') {
            let kl = k.trim().to_ascii_lowercase();
            if kl == "content-length" {
                content_len = v.trim().parse::<usize>().unwrap_or(0).min(1024 * 1024);
            } else if kl == "x-sf-desktop-token" {
                supplied_tok = v.trim().to_string();
            }
        }
    }

    if !ct_eq(supplied_tok.as_bytes(), expected_token.as_bytes()) {
        write_http_json(&mut stream, 401, &json!({ "ok": false, "detail": "invalid desktop token" }));
        return;
    }

    let mut body_buf = vec![0u8; content_len];
    if content_len > 0 && reader.read_exact(&mut body_buf).is_err() {
        write_http_json(&mut stream, 400, &json!({ "ok": false, "detail": "incomplete request body" }));
        return;
    }
    let payload: Value = serde_json::from_slice(&body_buf).unwrap_or_else(|_| json!({}));

    let actions = match actions_slot.lock().unwrap().clone() {
        Some(a) => a,
        None => {
            write_http_json(&mut stream, 500, &json!({ "ok": false, "detail": "desktop actions not ready" }));
            return;
        }
    };

    match path {
        "/ctl/status" => {
            let (ver, port, code_dir) = actions.sidecar.current_info();
            write_http_json(
                &mut stream,
                200,
                &json!({
                    "ok": true,
                    "version": ver,
                    "port": port,
                    "code_dir": code_dir.display().to_string(),
                    "data_dir": actions.sidecar.paths.data_dir.display().to_string()
                }),
            );
        }
        "/ctl/open_data_dir" => match actions.open_folder(&actions.sidecar.paths.data_dir) {
            Ok(v) => write_http_json(&mut stream, 200, &v),
            Err(m) => write_http_json(&mut stream, 400, &json!({ "ok": false, "detail": m })),
        },
        "/ctl/open_logs_dir" => match actions.open_folder(&actions.sidecar.paths.data_dir.join("logs")) {
            Ok(v) => write_http_json(&mut stream, 200, &v),
            Err(m) => write_http_json(&mut stream, 400, &json!({ "ok": false, "detail": m })),
        },
        "/ctl/hide_window" => {
            if let Some(win) = actions.app.get_webview_window("main") {
                let _ = win.hide();
            }
            write_http_json(&mut stream, 200, &json!({ "ok": true, "message": "已隐藏到系统托盘" }));
        }
        "/ctl/pick_local_update" => {
            let busy = match actions.try_begin_op() {
                Ok(g) => g,
                Err(m) => {
                    write_http_json(&mut stream, 409, &json!({ "ok": false, "detail": m }));
                    return;
                }
            };
            let explicit = if explicit_override_allowed() {
                payload.get("zip_path").and_then(Value::as_str)
            } else {
                None
            };
            let Some(zip_path) = actions.pick_local_zip_path(explicit) else {
                write_http_json(&mut stream, 200, &json!({ "ok": true, "cancelled": true, "message": "已取消选择更新包" }));
                return;
            };
            match actions.stage_local_zip(&zip_path, None) {
                Ok((meta, staging_dir)) => {
                    let ver = meta.version.clone();
                    write_http_json(
                        &mut stream,
                        200,
                        &json!({
                            "ok": true,
                            "reloading": true,
                            "version": ver,
                            "message": format!("更新包 v{ver} 校验通过，正在备份数据库并切换版本...")
                        }),
                    );
                    let act = actions.clone();
                    std::thread::spawn(move || {
                        let _busy_guard = busy;
                        std::thread::sleep(Duration::from_millis(120));
                        if let Err(e) = act.activate_staged_slot_locked(meta, staging_dir) {
                            append_desktop_log(&act.sidecar.paths.data_dir, &format!("Async hot-update error: {e}"));
                            notify_async_error("SoulFlow 热更新失败", &e);
                        }
                    });
                }
                Err(m) => write_http_json(&mut stream, 400, &json!({ "ok": false, "detail": m })),
            }
        }
        "/ctl/check_remote_update" => {
            let busy = match actions.try_begin_op() {
                Ok(g) => g,
                Err(m) => {
                    write_http_json(&mut stream, 409, &json!({ "ok": false, "detail": m }));
                    return;
                }
            };
            let url = if explicit_override_allowed() {
                payload.get("manifest_url").and_then(Value::as_str)
            } else {
                None
            };
            let (cur_ver, _, _) = actions.sidecar.current_info();
            match actions.fetch_and_stage_remote_update(url) {
                Ok(None) => write_http_json(
                    &mut stream,
                    200,
                    &json!({
                        "ok": true,
                        "up_to_date": true,
                        "version": cur_ver,
                        "message": format!("当前已是最新版本 v{cur_ver}")
                    }),
                ),
                Ok(Some((meta, staging_dir))) => {
                    let ver = meta.version.clone();
                    write_http_json(
                        &mut stream,
                        200,
                        &json!({
                            "ok": true,
                            "reloading": true,
                            "version": ver,
                            "message": format!("已下载并校验 v{ver}，正在备份数据库并切换版本...")
                        }),
                    );
                    let act = actions.clone();
                    std::thread::spawn(move || {
                        let _busy_guard = busy;
                        std::thread::sleep(Duration::from_millis(120));
                        if let Err(e) = act.activate_staged_slot_locked(meta, staging_dir) {
                            append_desktop_log(&act.sidecar.paths.data_dir, &format!("Async remote-update error: {e}"));
                            notify_async_error("SoulFlow 在线更新失败", &e);
                        }
                    });
                }
                Err(m) => {
                    append_desktop_log(&actions.sidecar.paths.data_dir, &format!("Remote update failed: {m}"));
                    write_http_json(&mut stream, 400, &json!({ "ok": false, "detail": m }));
                }
            }
        }
        "/ctl/rollback_version" => {
            let busy = match actions.try_begin_op() {
                Ok(g) => g,
                Err(m) => {
                    write_http_json(&mut stream, 409, &json!({ "ok": false, "detail": m }));
                    return;
                }
            };
            match actions.validate_rollback_target() {
                Ok((prev, prev_dir, cur_active)) => {
                    let prev_label = prev.clone();
                    write_http_json(
                        &mut stream,
                        200,
                        &json!({
                            "ok": true,
                            "reloading": true,
                            "version": prev_label,
                            "message": format!("正在备份数据库并回滚到 v{prev_label}...")
                        }),
                    );
                    let act = actions.clone();
                    std::thread::spawn(move || {
                        let _busy_guard = busy;
                        std::thread::sleep(Duration::from_millis(120));
                        if let Err(e) = act.execute_rollback_locked(prev, prev_dir, cur_active) {
                            append_desktop_log(&act.sidecar.paths.data_dir, &format!("Async rollback error: {e}"));
                            notify_async_error("SoulFlow 版本回滚失败", &e);
                        }
                    });
                }
                Err(m) => write_http_json(&mut stream, 400, &json!({ "ok": false, "detail": m })),
            }
        }
        "/ctl/restart_backend" => {
            let busy = match actions.try_begin_op() {
                Ok(g) => g,
                Err(m) => {
                    write_http_json(&mut stream, 409, &json!({ "ok": false, "detail": m }));
                    return;
                }
            };
            write_http_json(
                &mut stream,
                200,
                &json!({ "ok": true, "reloading": true, "message": "正在重启后端服务..." }),
            );
            let act = actions.clone();
            std::thread::spawn(move || {
                let _busy_guard = busy;
                std::thread::sleep(Duration::from_millis(120));
                if let Err(e) = act.restart_backend_locked() {
                    append_desktop_log(&act.sidecar.paths.data_dir, &format!("Async restart error: {e}"));
                    notify_async_error("SoulFlow 后端重启失败", &e);
                }
            });
        }
        "/ctl/quit" => {
            let stop_anchor = payload
                .get("stop_anchor")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            write_http_json(&mut stream, 200, &json!({ "ok": true, "quitting": true }));
            let act_clone = actions.clone();
            std::thread::spawn(move || {
                act_clone.wait_op_and_quit(stop_anchor);
                act_clone.app.exit(0);
            });
        }
        _ => write_http_json(&mut stream, 404, &json!({ "ok": false, "detail": format!("未知桌面控制指令: {path}") })),
    }
}
